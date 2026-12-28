from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from ..classifier import ModelClient, classify_list
from ..config import Config
from ..db import Database, jdump, new_id, now_iso
from ..fetcher import Fetcher
from ..gateway import BudgetExceeded, BudgetGuard, ToolGateway
from .common import archive_fetch, call_with_approval
from .discovery import VERSION, fetch_result_to_dict
from .state import RunState


def build_monitor_graph(
    *,
    db: Database,
    config: Config,
    fetcher: Fetcher,
    gateway: ToolGateway,
    model: ModelClient | None = None,
    artifacts_dir: Path | None = None,
    batch_size: int = 4,
    checkpointer: Any | None = None,
):
    def load_baseline(state: RunState) -> dict[str, Any]:
        src = config.source(state["source_id"])
        prev = db.one(
            "SELECT snapshot_id FROM snapshots WHERE source_id=? AND status IN ('completed','reviewing') ORDER BY created_at DESC LIMIT 1",
            (state["source_id"],),
        )
        baseline_id = prev["snapshot_id"] if prev else None
        snapshot_id = new_id("snap")
        db.insert(
            "snapshots",
            {
                "snapshot_id": snapshot_id,
                "source_id": state["source_id"],
                "run_id": state["run_id"],
                "run_date": now_iso()[:10],
                "scope_json": jdump({"pipeline": "monitor", "baseline_snapshot": baseline_id}),
                "budget_json": jdump(state["budget"]),
                "status": "running",
                "config_snapshot_json": jdump(state["config_snapshot"]),
                "created_at": now_iso(),
                "finished_at": None,
            },
        )
        db.append_event(state["run_id"], "load_baseline", "baseline_loaded", {"baseline": baseline_id})
        return {
            "snapshot_id": snapshot_id,
            "baseline_snapshot_id": baseline_id,
            "frontier": [src.home_url],
            "visited": [],
            "steps": 0,
            "fetched_state_ids": [],
            "observation_ids": [],
            "proposals": [],
            "change_ids": [],
            "errors": [],
            "phase": "running",
        }

    def fetch_delta(state: RunState) -> dict[str, Any]:
        src = config.source(state["source_id"])
        frontier = list(state.get("frontier", []))
        visited = set(state.get("visited", []))
        fetched = list(state.get("fetched_state_ids", []))
        errors = list(state.get("errors", []))
        steps = int(state.get("steps", 0))
        guard = BudgetGuard(db, state["run_id"], state["budget"])

        # 基线父页复查优先：来自上期已保存的父页面 URL
        if state.get("baseline_snapshot_id"):
            parents = db.all(
                "SELECT DISTINCT final_url FROM page_states WHERE snapshot_id=? ORDER BY fetched_at DESC LIMIT ?",
                (state["baseline_snapshot_id"], batch_size),
            )
            for p in parents:
                if p["final_url"] not in frontier:
                    frontier.append(p["final_url"])

        for _ in range(batch_size):
            if not frontier or steps >= batch_size:
                break
            url = frontier.pop(0)
            if url in visited:
                continue
            try:
                guard.reserve(requests=1, agent_role="executor")
            except BudgetExceeded:
                db.append_event(state["run_id"], "fetch_delta", "budget_stop", {"frontier_remaining": len(frontier)})
                break
            args = {"url": url, "allowed_hosts": src.allowed_hosts}
            res = call_with_approval(
                gateway, state, "fetch_delta", "http_get", args,
                lambda a: fetch_result_to_dict(fetcher.fetch(a["url"], a["allowed_hosts"]), artifacts_dir),
                classification="external",
                rationale=f"每日复查 {url}",
            )
            if res.get("rejected"):
                continue
            visited.add(url)
            steps += 1
            state_id, _, _ = archive_fetch(db, state, res)
            fetched.append(state_id)
            if res.get("failure_reasons"):
                errors.append({"url": url, "reasons": res["failure_reasons"]})
                continue
            edges = db.all("SELECT * FROM entry_edges WHERE source_state_id=?", (state_id,))
            text = " ".join(e.get("context", "") for e in edges)
            verdict = classify_list(title=res.get("title") or "", url=url, text=text, edges=edges, model=model)
            evidence_rows = db.all("SELECT evidence_id FROM evidence WHERE from_state_id=?", (state_id,))
            db.insert(
                "position_observations",
                {
                    "obs_id": new_id("obs"),
                    "snapshot_id": state["snapshot_id"],
                    "position_candidate_id": None,
                    "raw_parent_url": None,
                    "raw_child_url": url,
                    "anchor_text": res.get("title"),
                    "breadcrumb": None,
                    "list_verdict": verdict["verdict"],
                    "evidence_ids_json": jdump([e["evidence_id"] for e in evidence_rows[:20]]),
                    "review_status": "auto",
                    "observed_at": now_iso(),
                },
            )
        return {"frontier": frontier, "visited": list(visited), "steps": steps, "fetched_state_ids": fetched, "errors": errors}

    def align_positions(state: RunState) -> dict[str, Any]:
        base = state.get("baseline_snapshot_id")
        proposals: list[dict[str, Any]] = []
        if base:
            old_rows = db.all("SELECT * FROM position_observations WHERE snapshot_id=?", (base,))
            new_rows = db.all("SELECT * FROM position_observations WHERE snapshot_id=?", (state["snapshot_id"],))
            old_urls = {r["raw_child_url"] for r in old_rows}
            new_urls = {r["raw_child_url"] for r in new_rows}
            for url in sorted(new_urls - old_urls):
                proposals.append(
                    {
                        "event_type": "新增路径候选",
                        "old_path": None,
                        "new_path": url,
                        "old_url": None,
                        "new_url": url,
                        "cause_class": "待核实",
                        "system_verdict": "本期新见，需确认是否上期未覆盖或真实新增",
                    }
                )
            for url in sorted(old_urls - new_urls):
                proposals.append(
                    {
                        "event_type": "疑似删除或采集缺抓",
                        "old_path": url,
                        "new_path": None,
                        "old_url": url,
                        "new_url": None,
                        "cause_class": "待核实",
                        "system_verdict": "上期有、本期无，需复查父页与目标网址区分入口撤下与缺抓",
                    }
                )
        db.append_event(state["run_id"], "align_positions", "aligned", {"proposals": len(proposals)})
        return {"proposals": proposals}

    def classify_changes(state: RunState) -> dict[str, Any]:
        change_ids: list[str] = []
        for p in state.get("proposals", []):
            event_id = new_id("evt")
            db.insert(
                "change_events",
                {
                    "event_id": event_id,
                    "from_snapshot": state.get("baseline_snapshot_id"),
                    "to_snapshot": state["snapshot_id"],
                    "position_id": None,
                    "event_type": p["event_type"],
                    "old_path": p["old_path"],
                    "new_path": p["new_path"],
                    "old_url": p["old_url"],
                    "new_url": p["new_url"],
                    "evidence_ids_json": "[]",
                    "cause_class": p["cause_class"],
                    "system_verdict": p["system_verdict"],
                    "review_status": "待核",
                    "detected_at": now_iso(),
                },
            )
            change_ids.append(event_id)
        return {"change_ids": change_ids}

    def draft_review_sheet(state: RunState) -> dict[str, Any]:
        decision = interrupt(
            {
                "type": "review_sheet",
                "events": db.all("SELECT * FROM change_events WHERE to_snapshot=?", (state["snapshot_id"],)),
                "visited": state.get("visited", []),
                "errors": state.get("errors", []),
            }
        )
        reviews = decision.get("reviews", {})
        for event_id, item in reviews.items():
            if isinstance(item, str):
                item = {"review_status": item}
            db.update(
                "change_events",
                "event_id",
                event_id,
                {
                    "review_status": item.get("review_status", "已确认"),
                    "cause_class": item.get("cause_class"),
                },
            )
        db.append_event(state["run_id"], "draft_review_sheet", "reviewed", {"count": len(reviews)})
        return {"phase": "reviewing"}

    def finalize(state: RunState) -> dict[str, Any]:
        db.update("snapshots", "snapshot_id", state["snapshot_id"], {"status": "completed", "finished_at": now_iso()})
        db.update(
            "runs",
            "run_id",
            state["run_id"],
            {"status": "completed", "updated_at": now_iso(), "finished_at": now_iso()},
        )
        if artifacts_dir:
            artifacts_dir.mkdir(parents=True, exist_ok=True)
            out = artifacts_dir / f"{state['run_id']}-changes.json"
            out.write_text(
                json.dumps(
                    {
                        "run_id": state["run_id"],
                        "snapshot_id": state["snapshot_id"],
                        "baseline_snapshot_id": state.get("baseline_snapshot_id"),
                        "change_ids": state.get("change_ids", []),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        db.append_event(state["run_id"], "finalize", "run_finished", {"status": "completed"})
        return {"phase": "completed"}

    graph = StateGraph(RunState)
    graph.add_node("load_baseline", load_baseline)
    graph.add_node("fetch_delta", fetch_delta)
    graph.add_node("align_positions", align_positions)
    graph.add_node("classify_changes", classify_changes)
    graph.add_node("draft_review_sheet", draft_review_sheet)
    graph.add_node("finalize", finalize)
    graph.add_edge(START, "load_baseline")
    graph.add_edge("load_baseline", "fetch_delta")
    graph.add_edge("fetch_delta", "align_positions")
    graph.add_edge("align_positions", "classify_changes")
    graph.add_edge("classify_changes", "draft_review_sheet")
    graph.add_edge("draft_review_sheet", "finalize")
    graph.add_edge("finalize", END)

    return graph.compile(checkpointer=checkpointer)
