from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from .classifier import ModelClient
from .credentials import resolve as resolve_credentials
from .config import Config, load_config
from .db import Database, jdump, jload, new_id, now_iso
from .fetcher import Fetcher
from .gateway import ToolGateway
from .graphs.discovery import build_discovery_graph
from .graphs.monitor import build_monitor_graph


class Runner:
    """创建/恢复 run，持有 checkpointer 与工具网关。"""

    def __init__(
        self,
        config_path: str | Path,
        *,
        base_dir: str | Path | None = None,
        fetcher: Fetcher | None = None,
        auto_approve: bool = False,
        use_model: bool = False,
    ):
        self.config_path = Path(config_path)
        self.base_dir = Path(base_dir) if base_dir else self.config_path.parent
        self.config: Config = load_config(self.config_path)
        self.db = Database(self.config.db_path(self.base_dir))
        self.db.init_db()
        self.artifacts_dir = self.base_dir / self.config.storage.get("artifacts_dir", "./artifacts")
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)

        cp_path = self.base_dir / "checkpoints.sqlite"
        self._cp_conn = sqlite3.connect(str(cp_path), check_same_thread=False)
        self.checkpointer = SqliteSaver(self._cp_conn)

        self.fetcher = fetcher or Fetcher(self.config)
        self.gateway = ToolGateway(self.db, self.config, auto_approve=auto_approve)

        creds = resolve_credentials() if use_model else None
        self.credentials_source = creds.source if creds else None
        model_id = creds.model if creds else self.config.models["routes"]["classifier"]["model"]
        self.model = ModelClient(creds.base_url, creds.api_key, model_id) if creds else None
        self._graphs: dict[str, Any] = {}

    def graph(self, pipeline: str):
        if pipeline not in self._graphs:
            kwargs = dict(
                db=self.db,
                config=self.config,
                fetcher=self.fetcher,
                gateway=self.gateway,
                model=self.model,
                artifacts_dir=self.artifacts_dir,
                checkpointer=self.checkpointer,
            )
            self._graphs[pipeline] = (
                build_discovery_graph(**kwargs) if pipeline == "discovery" else build_monitor_graph(**kwargs)
            )
        return self._graphs[pipeline]

    def start_run(
        self,
        source_id: str,
        pipeline: str = "discovery",
        *,
        budget_override: dict[str, Any] | None = None,
        arm: str = "baseline",
        resume: Any = None,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        self.config.source(source_id)
        if pipeline not in ("discovery", "monitor"):
            raise ValueError("pipeline must be discovery | monitor")

        if run_id:
            row = self.db.one("SELECT * FROM runs WHERE run_id=?", (run_id,))
            if not row:
                raise KeyError(run_id)
        else:
            run_id = new_id("run")
            budget = dict(self.config.models.get("budget", {}))
            budget.update(budget_override or {})
            self.db.insert(
                "runs",
                {
                    "run_id": run_id,
                    "source_id": source_id,
                    "pipeline": pipeline,
                    "arm": arm,
                    "status": "created",
                    "config_snapshot_json": jdump(self.config.frozen_snapshot()),
                    "budget_limit_json": jdump(budget),
                    "budget_used_json": jdump({"requests": 0, "tokens": 0, "cost": 0.0}),
                    "error_json": None,
                    "created_at": now_iso(),
                    "updated_at": now_iso(),
                    "finished_at": None,
                },
            )

        row = self.db.one("SELECT * FROM runs WHERE run_id=?", (run_id,))
        state: dict[str, Any] = {
            "run_id": run_id,
            "source_id": row["source_id"],
            "pipeline": row["pipeline"],
            "arm": row["arm"],
            "config_snapshot": jload(row["config_snapshot_json"]),
            "budget": jload(row["budget_limit_json"]),
        }
        graph = self.graph(row["pipeline"])
        cfg = {"configurable": {"thread_id": run_id}}
        result = graph.invoke(state if resume is None else Command(resume=resume), config=cfg)
        if "__interrupt__" in result:
            self.db.update("runs", "run_id", run_id, {"status": "awaiting_review", "updated_at": now_iso()})
            self.db.append_event(run_id, "runner", "interrupted", {"interrupt": str(result["__interrupt__"])[:400]})
            return {
                "run_id": run_id,
                "status": "awaiting_review",
                "interrupt": result["__interrupt__"],
                "result": {k: v for k, v in result.items() if not k.startswith("__")},
            }
        status = result.get("phase") or "completed"
        self.db.update("runs", "run_id", run_id, {"status": status, "updated_at": now_iso()})
        return {"run_id": run_id, "status": status, "result": result}

    def resume(self, run_id: str, decision: Any) -> dict[str, Any]:
        row = self.db.one("SELECT * FROM runs WHERE run_id=?", (run_id,))
        if not row:
            raise KeyError(run_id)
        return self.start_run(
            row["source_id"],
            row["pipeline"],
            resume=decision,
            run_id=run_id,
        )

    def status(self, run_id: str) -> dict[str, Any] | None:
        return self.db.one("SELECT * FROM runs WHERE run_id=?", (run_id,))

    def pending_approvals(self) -> list[dict[str, Any]]:
        return self.db.all("SELECT * FROM approval_requests WHERE status='pending' ORDER BY created_at")

    def decide_approval(
        self,
        request_id: str,
        decision: str,
        *,
        edited_args: dict[str, Any] | None = None,
        note: str = "",
        executor: Any = None,
    ) -> dict[str, Any]:
        return self.gateway.decide(request_id, decision, edited_args=edited_args, note=note, executor=executor)
