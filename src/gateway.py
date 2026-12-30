from __future__ import annotations

import hashlib
import time
from typing import Any, Callable

from .config import Config
from .db import Database, jdump, jload, new_id, now_iso


class ApprovalRequired(Exception):
    def __init__(self, request_id: str, proposal_hash: str):
        super().__init__(f"approval required: {request_id}")
        self.request_id = request_id
        self.proposal_hash = proposal_hash


class BudgetExceeded(Exception):
    pass


class PolicyViolation(Exception):
    pass


def canonical_hash(obj: Any) -> str:
    return hashlib.sha256(jdump(obj).encode("utf-8")).hexdigest()


class PolicyEngine:
    def __init__(self, config: Config):
        self.config = config

    def check_host(self, url: str, allowed_hosts: list[str] | None = None) -> None:
        from urllib.parse import urlparse

        host = (urlparse(url).hostname or "").lower()
        allowed = set(allowed_hosts or [])
        if not allowed:
            return
        if host not in allowed and not any(host.endswith("." + h) for h in allowed):
            raise PolicyViolation(f"host not allowed: {host}")

    def check_write_path(self, path: str) -> None:
        from pathlib import Path

        allowed = self.config.policies.get("allowed_write_paths", [])
        if not allowed:
            return
        p = Path(path).resolve()
        if not any(p.is_relative_to(Path(a).resolve()) for a in allowed):
            raise PolicyViolation(f"write path not allowed: {p}")


class BudgetGuard:
    def __init__(self, db: Database, run_id: str, limit: dict[str, Any]):
        self.db = db
        self.run_id = run_id
        self.limit = limit

    def used(self) -> dict[str, float]:
        rows = self.db.all("SELECT * FROM budget_entries WHERE run_id=?", (self.run_id,))
        return {
            "requests": sum(r["requests"] for r in rows),
            "actions": sum(r["actions"] for r in rows),
            "tokens": sum(r["input_tokens"] + r["output_tokens"] for r in rows),
            "cost": sum(r["actual_cost"] or r["estimated_cost"] for r in rows),
        }

    def reserve(
        self,
        *,
        requests: int = 0,
        actions: int = 0,
        tokens: int = 0,
        cost: float = 0.0,
        channel: str = "http",
        agent_role: str = "executor",
        model_id: str = "none",
    ) -> dict[str, float]:
        used = self.used()
        projected = {
            "requests": used["requests"] + requests,
            "actions": used["actions"] + actions,
            "tokens": used["tokens"] + tokens,
            "cost": used["cost"] + cost,
        }
        for key, value in projected.items():
            cap = self.limit.get(f"per_run_{key}")
            if cap is not None and value > cap:
                raise BudgetExceeded(f"{key} budget exceeded: {value} > {cap}")
        self.db.insert(
            "budget_entries",
            {
                "id": new_id("bud"),
                "run_id": self.run_id,
                "agent_role": agent_role,
                "model_id": model_id,
                "channel": channel,
                "requests": requests,
                "actions": actions,
                "input_tokens": tokens,
                "estimated_cost": cost,
                "created_at": now_iso(),
            },
        )
        self.db.update(
            "runs",
            "run_id",
            self.run_id,
            {"budget_used_json": jdump(projected), "updated_at": now_iso()},
        )
        return projected


class ToolGateway:
    """所有抓取、解析、数据库写与外部请求的唯一入口。"""

    def __init__(self, db: Database, config: Config, auto_approve: bool = False):
        self.db = db
        self.config = config
        self.policy = PolicyEngine(config)
        self.auto_approve = auto_approve

    def _cache(self, idempotency_key: str) -> dict[str, Any] | None:
        row = self.db.one("SELECT * FROM tool_calls WHERE idempotency_key=? AND status='done'", (idempotency_key,))
        return jload(row["result_json"]) if row else None

    def _record_call(
        self,
        *,
        run_id: str,
        node: str,
        tool_name: str,
        args: dict[str, Any],
        args_hash: str,
        result: Any,
        key: str,
        ms: int,
    ) -> None:
        self.db.insert(
            "tool_calls",
            {
                "id": new_id("call"),
                "run_id": run_id,
                "node": node,
                "tool_name": tool_name,
                "args_hash": args_hash,
                "args_json": jdump(args),
                "result_json": jdump(result),
                "status": "done",
                "idempotency_key": key,
                "duration_ms": ms,
                "created_at": now_iso(),
            },
        )

    def call(
        self,
        run_id: str,
        node: str,
        tool_name: str,
        args: dict[str, Any],
        executor: Callable[[dict[str, Any]], Any],
        *,
        classification: str = "read",
        rationale: str = "",
    ) -> Any:
        if classification == "external":
            url = args.get("url", "")
            self.policy.check_host(url, args.get("allowed_hosts"))
        elif classification == "write" and "path" in args:
            self.policy.check_write_path(args["path"])

        key = canonical_hash({"run_id": run_id, "node": node, "tool_name": tool_name, "args": args})
        cached = self._cache(key)
        if cached is not None:
            self.db.append_event(run_id, node, "tool_cache_hit", {"tool": tool_name, "key": key})
            return cached

        approve = classification in ("write", "external") and bool(self.config.policies.get("write_approval", True))
        if approve and not self.auto_approve:
            proposal_hash = canonical_hash({"key": key, "tool_name": tool_name, "args": args})
            req_id = new_id("apr")
            self.db.insert(
                "approval_requests",
                {
                    "id": req_id,
                    "run_id": run_id,
                    "node": node,
                    "tool_call_id": None,
                    "action_type": tool_name,
                    "target_json": jdump(args),
                    "diff_text": args.get("diff_text"),
                    "rationale": rationale or f"{node} requested {tool_name}",
                    "risk_level": "high" if classification == "external" else "medium",
                    "proposal_hash": proposal_hash,
                    "status": "pending",
                    "created_at": now_iso(),
                },
            )
            self.db.append_event(run_id, node, "approval_required", {"request_id": req_id})
            raise ApprovalRequired(req_id, proposal_hash)

        started = time.monotonic()
        result = executor(args)
        ms = int((time.monotonic() - started) * 1000)
        self._record_call(
            run_id=run_id,
            node=node,
            tool_name=tool_name,
            args=args,
            args_hash=canonical_hash(args),
            result=result,
            key=key,
            ms=ms,
        )
        self.db.append_event(run_id, node, "tool_done", {"tool": tool_name, "duration_ms": ms})
        return result

    def pending_for(self, run_id: str, node: str, action_type: str) -> dict[str, Any] | None:
        return self.db.one(
            "SELECT * FROM approval_requests WHERE run_id=? AND node=? AND action_type=? AND status='pending' ORDER BY created_at DESC LIMIT 1",
            (run_id, node, action_type),
        )

    def decide(
        self,
        request_id: str,
        decision: str,
        *,
        edited_args: dict[str, Any] | None = None,
        note: str = "",
        executor: Callable[[dict[str, Any]], Any] | None = None,
    ) -> dict[str, Any]:
        if decision not in ("approve", "edit", "reject"):
            raise ValueError("decision must be approve | edit | reject")
        req = self.db.one("SELECT * FROM approval_requests WHERE id=?", (request_id,))
        if not req:
            raise KeyError(request_id)
        if req["status"] != "pending":
            raise ValueError(f"request already decided: {req['status']}")

        target = edited_args if decision == "edit" and edited_args is not None else jload(req["target_json"])
        if decision == "edit":
            new_hash = canonical_hash(
                {"key": canonical_hash({"run_id": req["run_id"], "node": req["node"], "tool_name": req["action_type"], "args": target}),
                 "tool_name": req["action_type"], "args": target}
            )
        else:
            new_hash = req["proposal_hash"]

        if decision == "reject":
            self.db.update(
                "approval_requests",
                "id",
                request_id,
                {"status": "rejected", "decision": "reject", "decided_at": now_iso()},
            )
            self.db.append_event(req["run_id"], req["node"], "approval_rejected", {"request_id": request_id, "note": note})
            return {"request_id": request_id, "status": "rejected", "proposal_hash": new_hash}

        if executor is None:
            raise ValueError("executor is required to approve an action")
        result = executor(target)
        key = canonical_hash({"run_id": req["run_id"], "node": req["node"], "tool_name": req["action_type"], "args": target})
        self._record_call(
            run_id=req["run_id"],
            node=req["node"],
            tool_name=req["action_type"],
            args=target,
            args_hash=canonical_hash(target),
            result=result,
            key=key,
            ms=0,
        )
        self.db.update(
            "approval_requests",
            "id",
            request_id,
            {
                "status": "approved",
                "decision": decision,
                "edited_args_json": jdump(target) if decision == "edit" else None,
                "proposal_hash": new_hash,
                "decided_at": now_iso(),
            },
        )
        self.db.append_event(req["run_id"], req["node"], "approval_approved", {"request_id": request_id, "decision": decision})
        return {"request_id": request_id, "status": "approved", "proposal_hash": new_hash, "result": result}
