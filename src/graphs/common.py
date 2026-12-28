from __future__ import annotations

from typing import Any, Callable

from langgraph.types import interrupt

from ..db import Database, jdump, jload, new_id, now_iso
from ..fetcher import extract_entries
from ..gateway import ApprovalRequired, ToolGateway


def call_with_approval(
    gateway: ToolGateway,
    state: dict[str, Any],
    node: str,
    tool_name: str,
    args: dict[str, Any],
    executor: Callable[[dict[str, Any]], Any],
    *,
    classification: str = "read",
    rationale: str = "",
) -> Any:
    """统一处理需要人工审批的工具调用；中断恢复时不重复创建提案。"""
    run_id = state["run_id"]
    pending = gateway.pending_for(run_id, node, tool_name)
    if pending is None:
        try:
            return gateway.call(
                run_id, node, tool_name, args, executor,
                classification=classification, rationale=rationale,
            )
        except ApprovalRequired as exc:
            pending = gateway.db.one("SELECT * FROM approval_requests WHERE id=?", (exc.request_id,))

    decision = interrupt(
        {
            "type": "approval_required",
            "request_id": pending["id"],
            "proposal_hash": pending.get("proposal_hash"),
            "target": jload(pending.get("target_json")),
            "rationale": pending.get("rationale"),
            "risk_level": pending.get("risk_level"),
        }
    )
    result = gateway.decide(
        pending["id"],
        decision["decision"],
        edited_args=decision.get("edited_args"),
        note=decision.get("note", ""),
        executor=executor,
    )
    if result["status"] == "rejected":
        return {"rejected": True, "request_id": pending["id"]}
    return result["result"]


def archive_fetch(db: Database, state: dict[str, Any], fetch_result: dict[str, Any]) -> tuple[str, list[dict[str, Any]], str]:
    """写入 page_states / entry_edges / evidence，返回 (state_id, edges, breadcrumb)。"""
    snapshot_id = state["snapshot_id"]
    state_id = new_id("st")
    db.insert(
        "page_states",
        {
            "state_id": state_id,
            "snapshot_id": snapshot_id,
            "final_url": fetch_result["final_url"],
            "status": fetch_result.get("status"),
            "title": fetch_result.get("title"),
            "html_hash": fetch_result.get("html_hash"),
            "text_chars": fetch_result.get("text_chars", 0),
            "module_count": fetch_result.get("module_count", 0),
            "anchor_count": fetch_result.get("anchor_count", 0),
            "archive_path": fetch_result.get("archive_path"),
            "fetched_at": now_iso(),
            "failure_reasons_json": jdump(fetch_result.get("failure_reasons", [])),
        },
    )
    edges, breadcrumb = extract_entries(fetch_result.get("html", ""), fetch_result["final_url"])
    edge_pairs = [(new_id("ev"), e) for e in edges]
    db.many(
        "entry_edges",
        [
            {
                "edge_id": ev_id,
                "snapshot_id": snapshot_id,
                "source_state_id": state_id,
                **e,
            }
            for ev_id, e in edge_pairs
        ],
    )
    evidence_rows = [
        {
            "evidence_id": ev_id,
            "snapshot_id": snapshot_id,
            "kind": "entry_edge",
            "from_state_id": state_id,
            "to_url": e["resolved_url"],
            "snippet": e["anchor_text"],
            "anchor_context": e["context"],
            "breadcrumb": breadcrumb,
            "list_signal": None,
            "source_group": e["source_type"],
            "created_at": now_iso(),
        }
        for ev_id, e in edge_pairs
    ]
    db.many("evidence", evidence_rows)
    return state_id, [{**e, "edge_id": ev_id} for ev_id, e in edge_pairs], breadcrumb
