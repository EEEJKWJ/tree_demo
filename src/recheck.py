from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .config import Config
from .db import Database, jdump, jload, now_iso
from .fetcher import Fetcher
from .gateway import BudgetExceeded, BudgetGuard, ToolGateway
from .graph_query import EvidenceGraph
from .graphs.common import archive_fetch, call_with_approval
from .graphs.discovery import fetch_result_to_dict


def _priority_queue(db: Database, state: dict[str, Any], max_rechecks: int) -> list[tuple[str, str]]:
    """按 父页 → 相邻栏目 → 目标列表 生成去重复查队列。"""
    snap = state["snapshot_id"]
    base = state.get("baseline_snapshot_id")
    graph = EvidenceGraph(db, snap)
    base_graph = EvidenceGraph(db, base) if base else None
    events = db.all("SELECT * FROM change_events WHERE to_snapshot=? AND review_status='待核'", (snap,))
    parents: list[str] = []
    targets: list[str] = []
    siblings: list[str] = []

    for ev in events:
        old_url, new_url = ev["old_url"], ev["new_url"]
        for u in (old_url, new_url):
            if not u:
                continue
            for e in (graph.entry_sources_for(u) + (base_graph.entry_sources_for(u) if base_graph else [])):
                if e["parent_url"] and e["parent_url"] not in parents:
                    parents.append(e["parent_url"])
            sib_list = []
            if base_graph:
                sib_list += base_graph.siblings_of(u)
            sib_list += graph.siblings_of(u)
            for s in sib_list:
                if s not in siblings and s not in parents:
                    siblings.append(s)
            if u not in targets:
                targets.append(u)

    # 首页作为父页复查的最高优先级（常见正式导航所在页）
    home = [u for u in graph.states if urlparse(u).path in ("", "/")]
    queue: list[tuple[str, str]] = []
    seen: set[str] = set()
    for url in home + parents + siblings + targets:
        if not url or url in seen:
            continue
        seen.add(url)
        kind = "父页复查" if url in home or url in parents else ("相邻栏目复查" if url in siblings else "目标列表复查")
        queue.append((url, kind))
        if len(queue) >= max_rechecks:
            break
    return queue


def recheck_suspects(
    *,
    db: Database,
    config: Config,
    fetcher: Fetcher,
    gateway: ToolGateway,
    state: dict[str, Any],
    artifacts_dir: Path | None = None,
    max_rechecks: int = 3,
) -> dict[str, Any]:
    """M2：疑点定向复查，把结果回写变更事件的证据与成因。"""
    source = config.source(state["source_id"])
    queue = _priority_queue(db, state, max_rechecks)
    guard = BudgetGuard(db, state["run_id"], state["budget"])
    rechecked: dict[str, dict[str, Any]] = {}
    new_evidence_by_url: dict[str, list[str]] = {}

    for url, kind in queue:
        try:
            guard.reserve(requests=1, agent_role="executor")
        except BudgetExceeded:
            db.append_event(state["run_id"], "verify_suspects", "budget_stop", {"frontier_remaining": len(queue)})
            break
        args = {"url": url, "allowed_hosts": source.allowed_hosts}
        res = call_with_approval(
            gateway, state, "verify_suspects", "http_recheck", args,
            lambda a: fetch_result_to_dict(fetcher.fetch(a["url"], a["allowed_hosts"]), artifacts_dir),
            classification="external",
            rationale=f"{kind}：{url}",
        )
        if res.get("rejected"):
            continue
        state_id, edges, _ = archive_fetch(db, state, res)
        rechecked[url] = {"kind": kind, "ok": not res.get("failure_reasons"), "reasons": res.get("failure_reasons", []), "state_id": state_id}
        new_evidence_by_url[url] = [e["edge_id"] for e in edges]
        db.append_event(
            state["run_id"],
            "verify_suspects",
            "recheck_done",
            {"url": url, "kind": kind, "ok": rechecked[url]["ok"], "edges": len(edges)},
        )

    events = db.all("SELECT * FROM change_events WHERE to_snapshot=? AND review_status='待核'", (state["snapshot_id"],))
    graph = EvidenceGraph(db, state["snapshot_id"])
    base_graph = EvidenceGraph(db, state["baseline_snapshot_id"]) if state.get("baseline_snapshot_id") else None
    updated = 0
    for ev in events:
        ev_id = ev["event_id"]
        old_url, new_url = ev["old_url"], ev["new_url"]
        ev_evidence = jload(ev["evidence_ids_json"], [])
        parent_urls = [
            e["parent_url"] for u in (old_url, new_url) if u
            for e in (graph.entry_sources_for(u) + (base_graph.entry_sources_for(u) if base_graph else []))
        ]
        parent_rechecks = [(p, rechecked[p]) for p in parent_urls if p in rechecked]
        target_recheck = rechecked.get(old_url) or rechecked.get(new_url)
        sibling_move = None
        for url, info in rechecked.items():
            if info["kind"] == "相邻栏目复查" and info["ok"]:
                for e in graph.out.get(url, []):
                    if old_url and e["child_url"] == old_url:
                        sibling_move = url
                        break

        changes: dict[str, Any] = {}
        verdict = ev["system_verdict"] or ""
        cause = ev["cause_class"]
        event_type = ev["event_type"]

        if parent_rechecks and not any(info["ok"] for _, info in parent_rechecks):
            cause = "采集缺抓"
            verdict += "；父页复查未成功，暂不能判定入口撤下"
        elif parent_rechecks and any(info["ok"] for _, info in parent_rechecks):
            ok_parent = next(p for p, info in parent_rechecks if info["ok"])
            still_has_old = old_url and any(
                e["child_url"] == old_url for e in graph.out.get(ok_parent, [])
            )
            if not still_has_old and target_recheck and target_recheck["ok"]:
                event_type = "入口撤下但可采集"
                cause = "网站真变化候选"
                verdict = "父页复查确认旧入口撤下，目标页面仍可访问；需区分入口撤下与栏目下线"
            elif still_has_old:
                verdict += "；父页复查仍可见原入口，倾向临时缺抓或显示差异"
        if sibling_move:
            event_type = "父级迁移/链路变更"
            cause = "网站真变化候选"
            new_url = sibling_move
            verdict = f"相邻栏目复查发现目标入口出现在 {sibling_move}，按父级迁移候选复核"
        elif target_recheck and not target_recheck["ok"] and event_type in ("入口撤下但可采集", "删除/下线候选"):
            event_type = "删除/下线候选"
            verdict += "；目标复查失败，需再确认是否下线"

        extra = []
        for url in parent_urls + [old_url, new_url] + ([sibling_move] if sibling_move else []):
            extra.extend(new_evidence_by_url.get(url, []))
        merged = list(dict.fromkeys(ev_evidence + extra))
        changes.update(
            {
                "event_type": event_type,
                "cause_class": cause,
                "system_verdict": verdict.strip(),
                "new_url": new_url,
                "evidence_ids_json": jdump(merged),
            }
        )
        db.update("change_events", "event_id", ev_id, changes)
        updated += 1

    return {"rechecked": rechecked, "updated_events": updated, "queue_size": len(queue)}
