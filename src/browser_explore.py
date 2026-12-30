from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any

from .browser_mcp import VISIBLE_LINKS_JS, PlaywrightMCPClient, record_browser_action
from .config import Config
from .credentials import resolve as resolve_credentials
from .db import Database, jdump, new_id, now_iso
from .fetcher import extract_entries
from .gateway import BudgetExceeded, BudgetGuard, ToolGateway

REF_RE = re.compile(r"\[ref=([a-zA-Z0-9_]+)\]")
MenuHint = re.compile(r"更多|展开|菜单|导航|栏目|切换|tab|视图", re.I)

POPUP_JS = """() => {
  const els = Array.from(document.querySelectorAll('div,section,aside'));
  const hit = els.find(e => { const s=getComputedStyle(e);
    return (s.position==='fixed'||s.position==='absolute') && parseInt(s.zIndex||'0',10)>100
      && /关闭|跳过|×/.test((e.innerText||'').slice(0,200)); });
  if(!hit) return null;
  const btn = Array.from(hit.querySelectorAll('button,a,span')).find(b=>/关闭|跳过|×|^X$/.test((b.innerText||'').trim()));
  if(!btn) return null;
  const label=(btn.innerText||'').trim().slice(0,60); btn.click(); return {clicked:label};
}"""

SCROLL_JS = """() => { const before=window.scrollY; window.scrollTo(0, document.body.scrollHeight);
  return {before, after: window.scrollY, height: document.body.scrollHeight}; }"""

EXPAND_JS = """() => {
  const cands = Array.from(document.querySelectorAll('[aria-expanded="false"], button, summary, a, span'));
  const hit = cands.find(e => { const s=getComputedStyle(e); const t=(e.innerText||'').trim();
    return s.display!=='none' && s.visibility!=='hidden' && t.length<=20 && /更多|展开|下拉|全部|菜单/.test(t); });
  if(!hit) return null;
  const label=(hit.innerText||'').trim().slice(0,60); hit.click(); return {clicked:label};
}"""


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
    starts = [p for p in (text.find("["), text.find("{")) if p >= 0]
    if not starts:
        return None
    try:
        return json.JSONDecoder().raw_decode(text[min(starts):])[0]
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


def _call_or_value(v: Any) -> Any:
    return v() if callable(v) else v


def _take_screenshot(client: PlaywrightMCPClient) -> str | None:
    try:
        txt = PlaywrightMCPClient.content_text(client.call("browser_take_screenshot"))
        m = re.search(r"\.playwright-mcp/[^\s\)\]]+\.png", txt)
        return m.group(0) if m else None
    except Exception:
        return None


def run_b1(
    *,
    db: Database,
    config: Config,
    gateway: ToolGateway,
    state: dict[str, Any],
    cli_path: str | Path,
    max_actions: int = 20,
) -> dict[str, Any]:
    """B1：Explorer 式交互序列（清遮挡 → 滚动 → 展开 → 点新入口），前后状态与截图写 G₀。"""
    source = config.source(state["source_id"])
    home = source.home_url
    guard = BudgetGuard(db, state["run_id"], state["budget"])
    client = PlaywrightMCPClient(cli_path, source.allowed_hosts)
    actions = 0
    links_total: dict[str, dict[str, str]] = {}
    before_hash: str | None = None
    clicked_refs: set[str] = set()
    expanded_labels: set[str] = set()
    current_url = home

    def observe_and_record(tool: str, args: dict[str, Any], txt: str, ms: int, kind: str, dom: str = "") -> None:
        nonlocal before_hash, actions
        links = _eval_links(client)
        dom = dom or _eval_dom_html(client)
        after_hash = hashlib.sha256(dom.encode("utf-8", "ignore")).hexdigest()[:16]
        sid = _archive_html_state(db, state, dom or (txt + "\n" + jdump(links[:50])), current_url)
        shot = _take_screenshot(client)
        record_browser_action(
            db, state=state, tool_name=tool, target=args, result_text=txt[:1000],
            page_state_id=sid, duration_ms=ms, arm="B1", links=links,
            before_hash=before_hash, after_hash=after_hash, screenshot_path=shot, action_kind=kind,
        )
        before_hash = after_hash
        for lk in links:
            if lk.get("h"):
                links_total[lk["h"]] = lk

    def spend() -> bool:
        nonlocal actions
        if actions >= max_actions:
            db.append_event(state["run_id"], "browser_explore", "budget_stop", {"actions": actions})
            return False
        try:
            guard.reserve(actions=1, channel="browser", agent_role="browser_executor")
            return True
        except BudgetExceeded:
            db.append_event(state["run_id"], "browser_explore", "budget_stop", {"actions": actions})
            return False

    try:
        # 0) 导航与首屏状态
        if spend():
            t0 = time.monotonic()
            res = client.call("browser_navigate", {"url": home})
            observe_and_record("browser_navigate", {"url": home}, PlaywrightMCPClient.content_text(res),
                               int((time.monotonic() - t0) * 1000), "navigate")
            actions += 1

        # 1) 清遮挡弹窗（有才花费）
        popup = _eval_json(client, POPUP_JS)
        if popup and spend():
            t0 = time.monotonic()
            observe_and_record("browser_evaluate:dismiss_popup", popup,
                               jdump(popup), int((time.monotonic() - t0) * 1000), "dismiss_popup")
            actions += 1

        # 2) 滚动加载
        scroll = _eval_json(client, SCROLL_JS)
        if scroll and scroll.get("height", 0) > scroll.get("before", 0) and spend():
            observe_and_record("browser_evaluate:scroll", scroll, jdump(scroll), 0, "scroll")
            actions += 1

        # 3) 展开 → 点新链接，交替执行直到预算用尽
        while actions < max_actions:
            if not spend():
                break
            actions += 1
            expanded = _eval_json(client, EXPAND_JS)
            if expanded and expanded.get("clicked") not in expanded_labels:
                expanded_labels.add(expanded["clicked"])
                observe_and_record("browser_evaluate:expand", expanded, jdump(expanded), 0, "expand")
                continue
            refs = [(r, l) for r, l in _snapshot_refs(client) if r not in clicked_refs]
            if not refs:
                break
            ref, label = refs[0]
            clicked_refs.add(ref)
            t0 = time.monotonic()
            try:
                res = client.call("browser_click", {"element": label, "ref": ref})
            except Exception as exc:
                db.append_event(state["run_id"], "browser_explore", "click_failed", {"ref": ref, "reason": str(exc)[:200]})
                continue
            observe_and_record("browser_click", {"element": label, "ref": ref},
                               PlaywrightMCPClient.content_text(res),
                               int((time.monotonic() - t0) * 1000), "click_link")
    finally:
        client.close()
    return {
        "arm": "B1",
        "actions": actions,
        "visible_links": len(links_total),
        "action_kinds": {k: sum(1 for a in db.all("SELECT action_kind FROM browser_actions WHERE run_id=?", (state["run_id"],)) if a["action_kind"] == k) for k in ("navigate", "dismiss_popup", "scroll", "expand", "click_link")},
        "sample_links": list(links_total.values())[:20],
    }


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
        "steps": _call_or_value(getattr(history, "number_of_steps", None)),
        "duration_s": _call_or_value(getattr(history, "total_duration_seconds", None)),
        "success": getattr(history, "success", None),
        "usage": getattr(history, "total_usage", lambda: None)(),
        "final_result": (
            history.final_result() if callable(getattr(history, "final_result", None))
            else str(getattr(history, "final_result", ""))
        )[:1000],
    }
