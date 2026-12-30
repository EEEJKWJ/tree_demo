from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
    site_id TEXT PRIMARY KEY,
    home_url TEXT NOT NULL,
    config_json TEXT NOT NULL,
    parser_version TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS snapshots (
    snapshot_id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    run_date TEXT NOT NULL,
    scope_json TEXT NOT NULL,
    budget_json TEXT NOT NULL,
    status TEXT NOT NULL,
    config_snapshot_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS page_states (
    state_id TEXT PRIMARY KEY,
    snapshot_id TEXT NOT NULL,
    final_url TEXT NOT NULL,
    status INTEGER,
    title TEXT,
    html_hash TEXT,
    text_chars INTEGER,
    module_count INTEGER,
    anchor_count INTEGER,
    archive_path TEXT,
    capture_source TEXT NOT NULL DEFAULT 'http',
    fetched_at TEXT NOT NULL,
    failure_reasons_json TEXT
);

CREATE TABLE IF NOT EXISTS entry_edges (
    edge_id TEXT PRIMARY KEY,
    snapshot_id TEXT NOT NULL,
    source_state_id TEXT NOT NULL,
    anchor_text TEXT,
    href TEXT,
    resolved_url TEXT,
    context TEXT,
    anchor_order INTEGER,
    source_type TEXT
);

CREATE TABLE IF NOT EXISTS browser_actions (
    action_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    snapshot_id TEXT NOT NULL,
    channel TEXT NOT NULL DEFAULT 'browser',
    tool_name TEXT NOT NULL,
    target_json TEXT NOT NULL,
    snapshot_hash TEXT,
    result_summary TEXT,
    page_state_id TEXT,
    duration_ms INTEGER,
    before_hash TEXT,
    after_hash TEXT,
    screenshot_path TEXT,
    action_kind TEXT,
    arm TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS evidence (
    evidence_id TEXT PRIMARY KEY,
    snapshot_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    from_state_id TEXT,
    to_url TEXT,
    snippet TEXT,
    anchor_context TEXT,
    breadcrumb TEXT,
    list_signal TEXT,
    source_group TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS column_entities (
    entity_id TEXT PRIMARY KEY,
    cluster_note TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS column_positions (
    position_id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    parent_position_id TEXT,
    path_key TEXT,
    name TEXT,
    url TEXT,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    status TEXT NOT NULL,
    match_basis_json TEXT
);

CREATE TABLE IF NOT EXISTS position_observations (
    obs_id TEXT PRIMARY KEY,
    snapshot_id TEXT NOT NULL,
    position_candidate_id TEXT,
    raw_parent_url TEXT,
    raw_child_url TEXT,
    anchor_text TEXT,
    breadcrumb TEXT,
    list_verdict TEXT NOT NULL,
    rule_verdict TEXT,
    evidence_ids_json TEXT NOT NULL,
    review_status TEXT NOT NULL,
    observed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trees (
    tree_id TEXT PRIMARY KEY,
    snapshot_id TEXT NOT NULL,
    accepted_observation_ids_json TEXT NOT NULL,
    generator_version TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS change_events (
    event_id TEXT PRIMARY KEY,
    from_snapshot TEXT,
    to_snapshot TEXT,
    position_id TEXT,
    event_type TEXT NOT NULL,
    old_path TEXT,
    new_path TEXT,
    old_url TEXT,
    new_url TEXT,
    evidence_ids_json TEXT NOT NULL,
    cause_class TEXT,
    system_verdict TEXT,
    review_status TEXT NOT NULL,
    detected_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS review_items (
    item_id TEXT PRIMARY KEY,
    snapshot_id TEXT NOT NULL,
    child_url TEXT,
    candidate_parents_json TEXT NOT NULL,
    conflict_reason TEXT,
    status TEXT NOT NULL,
    decision TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS annotations (
    unit_id TEXT PRIMARY KEY,
    reviewer_code TEXT,
    verdict TEXT,
    reason TEXT,
    entity_group TEXT,
    trial_flag INTEGER,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    pipeline TEXT NOT NULL,
    arm TEXT NOT NULL DEFAULT 'baseline',
    status TEXT NOT NULL,
    config_snapshot_json TEXT NOT NULL,
    budget_limit_json TEXT NOT NULL,
    budget_used_json TEXT NOT NULL,
    error_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS run_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    node TEXT,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tool_calls (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    node TEXT,
    tool_name TEXT NOT NULL,
    args_hash TEXT NOT NULL,
    args_json TEXT NOT NULL,
    result_json TEXT,
    status TEXT NOT NULL,
    idempotency_key TEXT UNIQUE NOT NULL,
    duration_ms INTEGER,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS approval_requests (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    node TEXT,
    tool_call_id TEXT,
    action_type TEXT NOT NULL,
    target_json TEXT NOT NULL,
    diff_text TEXT,
    rationale TEXT,
    risk_level TEXT NOT NULL,
    proposal_hash TEXT NOT NULL,
    status TEXT NOT NULL,
    decision TEXT,
    edited_args_json TEXT,
    decided_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS model_calls (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    arm TEXT,
    role TEXT NOT NULL,
    model_id TEXT NOT NULL,
    input_json TEXT NOT NULL,
    output_json TEXT,
    tokens INTEGER,
    cost REAL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS budget_entries (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    agent_role TEXT,
    model_id TEXT,
    channel TEXT NOT NULL DEFAULT 'http',
    requests INTEGER NOT NULL DEFAULT 0,
    actions INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    estimated_cost REAL NOT NULL DEFAULT 0,
    actual_cost REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_page_states_snapshot ON page_states(snapshot_id);
CREATE INDEX IF NOT EXISTS idx_edges_snapshot ON entry_edges(snapshot_id);
CREATE INDEX IF NOT EXISTS idx_evidence_snapshot ON evidence(snapshot_id);
CREATE INDEX IF NOT EXISTS idx_obs_snapshot ON position_observations(snapshot_id);
CREATE INDEX IF NOT EXISTS idx_events_run ON run_events(run_id, seq);
CREATE INDEX IF NOT EXISTS idx_approvals_status ON approval_requests(status);
CREATE INDEX IF NOT EXISTS idx_changes_snapshots ON change_events(from_snapshot, to_snapshot);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


class Database:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_db(self) -> None:
        with self.connect() as conn:
            conn.executescript(SCHEMA)
            # 兼容旧库：补新增列
            migrations = {
                "page_states": [("capture_source", "TEXT NOT NULL DEFAULT 'http'")],
                "budget_entries": [
                    ("channel", "TEXT NOT NULL DEFAULT 'http'"),
                    ("actions", "INTEGER NOT NULL DEFAULT 0"),
                ],
                "position_observations": [("rule_verdict", "TEXT")],
                "browser_actions": [
                    ("before_hash", "TEXT"),
                    ("after_hash", "TEXT"),
                    ("screenshot_path", "TEXT"),
                    ("action_kind", "TEXT"),
                ],
            }
            for table, cols in migrations.items():
                existing = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
                for name, ddl in cols:
                    if name not in existing:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")

    def insert(self, table: str, data: dict[str, Any]) -> str:
        cols = list(data.keys())
        placeholders = ",".join("?" for _ in cols)
        sql = f"INSERT INTO {table} ({','.join(cols)}) VALUES ({placeholders})"
        with self.connect() as conn:
            conn.execute(sql, [data[c] for c in cols])
        return str(data.get(next((k for k in ("run_id", "snapshot_id", "state_id", "evidence_id", "id") if k in data), "id")))

    def many(self, table: str, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        cols = list(rows[0].keys())
        placeholders = ",".join("?" for _ in cols)
        sql = f"INSERT INTO {table} ({','.join(cols)}) VALUES ({placeholders})"
        with self.connect() as conn:
            conn.executemany(sql, [[r[c] for c in cols] for r in rows])

    def update(self, table: str, pk: str, value: Any, changes: dict[str, Any]) -> None:
        if not changes:
            return
        sets = ",".join(f"{k}=?" for k in changes)
        sql = f"UPDATE {table} SET {sets} WHERE {pk}=?"
        with self.connect() as conn:
            conn.execute(sql, [*changes.values(), value])

    def one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(sql, params).fetchone()
            return dict(row) if row else None

    def all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def append_event(self, run_id: str, node: str, event_type: str, payload: dict[str, Any]) -> None:
        with self.connect() as conn:
            seq = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM run_events WHERE run_id=?", (run_id,)).fetchone()[0]
            conn.execute(
                "INSERT INTO run_events (run_id, seq, node, event_type, payload_json, created_at) VALUES (?,?,?,?,?,?)",
                (run_id, seq, node, event_type, json.dumps(payload, ensure_ascii=False), now_iso()),
            )


def jdump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True)


def jload(text: str | None, default: Any = None) -> Any:
    if not text:
        return default
    return json.loads(text)
