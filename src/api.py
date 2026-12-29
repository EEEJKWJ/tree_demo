from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse

from .db import jdump, now_iso
from .runner import Runner


class StartRunRequest(BaseModel):
    source_id: str = "forestry"
    pipeline: str = "discovery"
    budget_override: dict[str, Any] | None = None
    arm: str = "baseline"


class ResumeRequest(BaseModel):
    decision: dict[str, Any]


class ApprovalDecisionRequest(BaseModel):
    decision: str
    edited_args: dict[str, Any] | None = None
    note: str = ""


class AnnotationRequest(BaseModel):
    unit_id: str
    reviewer_code: str
    verdict: str
    reason: str = ""
    entity_group: str = ""
    trial_flag: int = 0


def _subtree_count(n: dict[str, Any]) -> int:
    return sum(1 + _subtree_count(c) for c in (n.get("c") or []))


def create_app(runner: Runner) -> FastAPI:
    app = FastAPI(title="tree_demo", version="0.3")

    @app.get("/health")
    def health():
        return {"status": "ok", "db": str(runner.db.path), "parser_version": "v0.2"}

    @app.get("/api/tree")
    def frontend_tree():
        """按企业前端原型 REAL_TREES / SITES 结构返回最终栏目树。"""
        from .export_tree import export_tree

        xlsx = runner.base_dir.parent / "data/delivery.xlsx"
        compact = runner.base_dir.parent / "data/exported/tree_compact.json"
        if xlsx.exists():
            export_tree(xlsx, compact.parent)
        if not compact.exists():
            raise HTTPException(404, "tree data not found")
        data = json.loads(compact.read_text(encoding="utf-8"))
        sites = [
            {
                "id": sid,
                "code": sid,
                "name": "国家林业和草原局",
                "url": "http://www.forestry.gov.cn/",
                "grade": "S",
                "status": "正常",
                "cols": sum(1 + _subtree_count(n) for n in tree),
                "tree": tree,
            }
            for sid, tree in data.items()
        ]
        return {"REAL_TREES": data, "SITES": sites}

    @app.get("/sources")
    def sources():
        return [
            {"site_id": s.site_id, "home_url": s.home_url, "allowed_hosts": s.allowed_hosts}
            for s in runner.config.sources
        ]

    @app.post("/runs")
    def start_run(req: StartRunRequest):
        return runner.start_run(
            req.source_id, req.pipeline, budget_override=req.budget_override, arm=req.arm
        )

    @app.get("/runs/{run_id}")
    def get_run(run_id: str):
        row = runner.status(run_id)
        if not row:
            raise HTTPException(404, "run not found")
        return row

    @app.get("/runs/{run_id}/events")
    async def run_events(run_id: str, after_seq: int = 0):
        if not runner.status(run_id):
            raise HTTPException(404, "run not found")

        def gen():
            sent = after_seq
            for _ in range(120):
                rows = runner.db.all(
                    "SELECT * FROM run_events WHERE run_id=? AND seq>? ORDER BY seq",
                    (run_id, sent),
                )
                for r in rows:
                    sent = r["seq"]
                    yield {
                        "event": r["event_type"],
                        "data": json.dumps(
                            {"seq": r["seq"], "node": r["node"], "payload": json.loads(r["payload_json"])},
                            ensure_ascii=False,
                        ),
                    }
                run = runner.status(run_id)
                if run["status"] in ("completed", "failed", "cancelled", "paused") and not rows:
                    break
                time.sleep(0.5)

        return EventSourceResponse(gen())

    @app.post("/runs/{run_id}/resume")
    def resume_run(run_id: str, req: ResumeRequest):
        try:
            return runner.resume(run_id, req.decision)
        except KeyError:
            raise HTTPException(404, "run not found")

    @app.post("/runs/{run_id}/pause")
    def pause_run(run_id: str):
        runner.db.update("runs", "run_id", run_id, {"status": "paused", "updated_at": now_iso()})
        return {"run_id": run_id, "status": "paused"}

    @app.post("/runs/{run_id}/cancel")
    def cancel_run(run_id: str):
        runner.db.update("runs", "run_id", run_id, {"status": "cancelled", "updated_at": now_iso()})
        return {"run_id": run_id, "status": "cancelled"}

    @app.get("/approvals")
    def approvals():
        return runner.pending_approvals()

    @app.post("/approvals/{request_id}")
    def decide_approval(request_id: str, req: ApprovalDecisionRequest):
        try:
            return runner.decide_approval(
                request_id,
                req.decision,
                edited_args=req.edited_args,
                note=req.note,
                executor=lambda args: {"applied": True, "args": args},
            )
        except KeyError:
            raise HTTPException(404, "approval request not found")
        except ValueError as exc:
            raise HTTPException(400, str(exc))

    @app.get("/trees")
    def trees(source_id: str | None = None, snapshot_id: str | None = None):
        sql = "SELECT * FROM trees"
        params: list[Any] = []
        if snapshot_id:
            sql += " WHERE snapshot_id=?"
            params.append(snapshot_id)
        return runner.db.all(sql, tuple(params))

    @app.get("/observations")
    def observations(snapshot_id: str | None = None, list_verdict: str | None = None):
        clauses, params = [], []
        if snapshot_id:
            clauses.append("snapshot_id=?")
            params.append(snapshot_id)
        if list_verdict:
            clauses.append("list_verdict=?")
            params.append(list_verdict)
        sql = "SELECT * FROM position_observations" + (" WHERE " + " AND ".join(clauses) if clauses else "")
        return runner.db.all(sql, tuple(params))

    @app.get("/changes")
    def changes(to_snapshot: str | None = None, review_status: str | None = None):
        clauses, params = [], []
        if to_snapshot:
            clauses.append("to_snapshot=?")
            params.append(to_snapshot)
        if review_status:
            clauses.append("review_status=?")
            params.append(review_status)
        sql = "SELECT * FROM change_events" + (" WHERE " + " AND ".join(clauses) if clauses else "")
        return runner.db.all(sql, tuple(params))

    @app.post("/annotations")
    def add_annotation(req: AnnotationRequest):
        runner.db.insert(
            "annotations",
            {
                "unit_id": req.unit_id,
                "reviewer_code": req.reviewer_code,
                "verdict": req.verdict,
                "reason": req.reason,
                "entity_group": req.entity_group,
                "trial_flag": req.trial_flag,
                "created_at": now_iso(),
            },
        )
        return {"unit_id": req.unit_id, "status": "saved"}

    @app.get("/runs/{run_id}/usage")
    def usage(run_id: str):
        return runner.db.all(
            "SELECT agent_role, model_id, SUM(requests) AS requests, "
            "SUM(input_tokens) AS input_tokens, SUM(output_tokens) AS output_tokens, "
            "SUM(estimated_cost) AS estimated_cost, SUM(actual_cost) AS actual_cost "
            "FROM budget_entries WHERE run_id=? GROUP BY agent_role, model_id",
            (run_id,),
        )

    @app.get("/evaluations/compare")
    def compare():
        return runner.db.all(
            "SELECT arm, pipeline, status, COUNT(*) AS runs FROM runs GROUP BY arm, pipeline, status"
        )

    return app
