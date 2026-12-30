from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any

from .browser_mcp import INTERACTIVE_JS, VISIBLE_LINKS_JS, PlaywrightMCPClient, record_browser_action
from .config import Config
from .credentials import resolve as resolve_credentials
from .db import Database, jdump, new_id, now_iso
from .fetcher import extract_entries
from .gateway import BudgetExceeded, BudgetGuard, ToolGateway

REF_RE = re.compile(r"\[ref=([a-zA-Z0-9_]+)\]")
MenuHint = re.compile(r"更多|展开|菜单|导航|栏目|切换|tab|视图", re.I)


def _archive_html_state(db: Database, state: dict[str, Any], html: str, url: str) -> str:
    sid = new_id("st")
    digest = hashlib.sha256(html.encode("utf-8", "ignore")).hexdigest()[:16]
    db.insert(
        "page_states",
        {
            "state_id": sid,
            "snapshot_id": state["snapshot_id"],
            "final_url": url,
            "status": 200,
            "title": "",
            "html_hash": digest,
            "text_chars": len(html),
            "module_count": 0,
            "anchor_count": len(extract_entries(html, url)[0]),
            "archive_path": None,
            "capture_source": "browser",
            "fetched_at": now_iso(),
            "failure_reasons_json": "[]",
        },
    )
    return sid


def _eval_json(client: PlaywrightMCPClient, js: str) -> Any:
    text = PlaywrightMCPClient.content_text(client.call("browser_evaluate", {"function": js}))
    i = text.find("[")
    if i < 0:
        return None
    try:
        return json.JSONDecoder().raw_decode(text[i:])[0]
    except Exception:
        return None


def _eval_links(client: PlaywrightMCPClient) -> list[dict[str, str]]:
    data = _eval_json(client, VISIBLE_LINKS_JS)
    return [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []


def _eval_dom_html(client: PlaywrightMCPClient) -> str:
    text = PlaywrightMCPClient.content_text(
        client.call("browser_evaluate", {"function": "() => document.documentElement.outerHTML"})
    )
    i = text.find("### Result")
    return text[i + len("### Result") :].strip() if i >= 0 else text.strip()


def _snapshot_refs(client: PlaywrightMCPClient) -> list[tuple[str, str]]:
    """从无障碍快照提取可点击引用；交互提示优先，其余链接按出现顺序兜底。"""
    text = PlaywrightMCPClient.content_text(client.call("browser_snapshot"))
    hinted: list[tuple[str, str]] = []
    others: list[tuple[str, str]] = []
    for line in text.splitlines():
        m = REF_RE.search(line)
        if not m:
            continue
        label = line[: m.start()].strip("- ").strip()
        if not any(k in label for k in ("link ", "button ", "tab ", "menuitem ", "summary ")):
            continue
        pair = (m.group(1), label[:80])
        (hinted if MenuHint.search(label) else others).append(pair)
    return (hinted + others)[:25]


def run_b1(
    *,
    db: Database,
    config: Config,
    gateway: ToolGateway,
    state: dict[str, Any],
    cli_path: str | Path,
    max_actions: int = 20,
) -> dict[str, Any]:
    """B1：Playwright MCP 确定性交互展开，逐动作写 browser_actions 与 G₀。"""
    source = config.source(state["source_id"])
    home = source.home_url
    guard = BudgetGuard(db, state["run_id"], state["budget"])
    client = PlaywrightMCPClient(cli_path, source.allowed_hosts)
    actions = 0
    links_total: dict[str, dict[str, str]] = {}
    current_url = home
    try:
        for tool, args in [("browser_navigate", {"url": home}), ("browser_snapshot", {})]:
            if actions >= max_actions:
                break
            guard.reserve(actions=1, channel="browser", agent_role="browser_executor")
            t0 = time.monotonic()
            res = client.call(tool, args)
            txt = PlaywrightMCPClient.content_text(res)
            dom = _eval_dom_html(client)
            sid = _archive_html_state(db, state, dom or txt, current_url)
            record_browser_action(
                db, state=state, tool_name=tool, target=args, result_text=txt,
                page_state_id=sid, duration_ms=int((time.monotonic() - t0) * 1000),
                arm="B1",
            )
            actions += 1
            if tool == "browser_navigate":
                links = _eval_links(client)
                record_browser_action(
                    db, state=state, tool_name="browser_evaluate:visible_links", target={"js": "VISIBLE_LINKS_JS"},
                    result_text=jdump(links[:50]), page_state_id=sid, duration_ms=0, arm="B1", links=links,
                )
                for lk in links:
                    if lk.get("h"):
                        links_total[lk["h"]] = lk

        while actions < max_actions:
            try:
                guard.reserve(actions=1, channel="browser", agent_role="browser_executor")
            except BudgetExceeded:
                db.append_event(state["run_id"], "browser_explore", "budget_stop", {"actions": actions})
                break
            refs = _snapshot_refs(client)
            if not refs:
                break
            ref, label = refs[0]
            t0 = time.monotonic()
            try:
                res = client.call("browser_click", {"element": label, "ref": ref})
            except Exception as exc:
                db.append_event(state["run_id"], "browser_explore", "click_failed", {"ref": ref, "reason": str(exc)[:200]})
                continue
            txt = PlaywrightMCPClient.content_text(res)
            links = _eval_links(client)
            dom = _eval_dom_html(client)
            sid = _archive_html_state(db, state, dom or (txt + "\n" + jdump(links[:50])), current_url)
            record_browser_action(
                db, state=state, tool_name="browser_click", target={"element": label, "ref": ref},
                result_text=txt[:1000], page_state_id=sid,
                duration_ms=int((time.monotonic() - t0) * 1000), arm="B1", links=links,
            )
            for lk in links:
                if lk.get("h"):
                    links_total[lk["h"]] = lk
            actions += 1
    finally:
        client.close()
    return {"arm": "B1", "actions": actions, "visible_links": len(links_total), "sample_links": list(links_total.values())[:20]}


def run_b2(
    *,
    db: Database,
    config: Config,
    gateway: ToolGateway,
    state: dict[str, Any],
    max_actions: int = 20,
) -> dict[str, Any]:
    """B2：Browser Use 自主探索对照臂，注册 G₀ 写入工具与预算检查，不赋予写树权。"""
    import os

    os.environ.setdefault("ANONYMIZED_TELEMETRY", "false")
    from browser_use import Agent, ChatOpenAI
    from browser_use.browser import Browser
    from browser_use.tools import Tools

    creds = resolve_credentials()
    if not creds:
        from . import credentials

        return {"arm": "B2", "actions": 0, "error": f"credentials unavailable ({credentials.LAST_ERROR or 'env and keychain both empty'})"}
    source = config.source(state["source_id"])
    guard = BudgetGuard(db, state["run_id"], state["budget"])
    tools = Tools()

    @tools.registry.action("把发现的栏目入口与本轮证据写入本系统的证据图 G₀；禁止直接改栏目树")
    async def write_evidence(text: str, url: str) -> str:
        sid = new_id("st")
        db.insert(
            "page_states",
            {
                "state_id": sid, "snapshot_id": state["snapshot_id"], "final_url": url or source.home_url,
                "status": 200, "title": text[:100] if text else "", "text_chars": len(text),
                "module_count": 0, "anchor_count": 1, "capture_source": "browser",
                "fetched_at": now_iso(), "failure_reasons_json": "[]",
            },
        )
        record_browser_action(
            db, state=state, tool_name="browser_use:write_evidence", target={"text": text[:200], "url": url},
            result_text=text[:1000], page_state_id=sid, duration_ms=0, arm="B2",
            links=[{"t": text[:120], "h": url}] if url else None,
        )
        return "recorded"

    task = (
        f"只研究 {source.home_url} 一个信源。展开可见的动态导航、菜单、标签页，"
        "列出所有可见栏目入口及其绝对网址，并用 write_evidence 工具逐条登记。"
        "不要提交表单、不要登录、不要修改任何树结构。"
    )
    try:
        guard.reserve(actions=max_actions, channel="browser", agent_role="browser_agent")
    except BudgetExceeded as exc:
        return {"arm": "B2", "actions": 0, "error": str(exc)}
    llm = ChatOpenAI(model=creds.model, api_key=creds.api_key, base_url=creds.base_url, temperature=0)
    browser = Browser("chromium", allowed_domains=source.allowed_hosts)
    agent = Agent(task=task, llm=llm, tools=tools, browser=browser)
    history = asyncio.run(agent.run(max_steps=max_actions, timeout=600))
    return {
        "arm": "B2",
        "actions_budget": max_actions,
        "steps": getattr(history, "number_of_steps", None),
        "duration_s": getattr(history, "total_duration_seconds", None),
        "success": getattr(history, "success", None),
        "usage": getattr(history, "total_usage", lambda: None)(),
        "final_result": (
            history.final_result() if callable(getattr(history, "final_result", None))
            else str(getattr(history, "final_result", ""))
        )[:1000],
    }
