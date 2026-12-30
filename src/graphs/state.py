from __future__ import annotations

from typing import Any, TypedDict


class RunState(TypedDict, total=False):
    run_id: str
    snapshot_id: str
    source_id: str
    pipeline: str
    phase: str
    config_snapshot: dict[str, Any]
    budget: dict[str, Any]
    arm: str
    frontier: list[str]
    visited: list[str]
    steps: int
    max_steps: int
    evidence_ids: list[str]
    fetched_state_ids: list[str]
    observation_ids: list[str]
    change_ids: list[str]
    baseline_snapshot_id: str | None
    proposals: list[dict[str, Any]]
    pending_approval: dict[str, Any] | None
    errors: list[dict[str, Any]]
    result: dict[str, Any]
    browser_result: dict[str, Any]
