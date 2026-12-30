from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from ..classifier import ModelClient, classify_list
from ..config import Config
from ..browser_explore import run_b1, run_b2
from ..db import Database, jdump, new_id, now_iso
from ..fetcher import Fetcher, FetchResult
from ..fusion import fuse_positions
from ..graph_query import EvidenceGraph
from ..gateway import BudgetExceeded, BudgetGuard, ToolGateway
from .common import archive_fetch, call_with_approval
from .state import RunState

VERSION = "v0.6-fusion"


def fetch_result_to_dict(r: FetchResult, artifacts_dir: Path | None = None) -> dict[str, Any]:
    data = {
        "final_url": r.final_url,
        "status": r.status,
        "html": r.html,
        "title": r.title,
        "text_chars": r.text_chars,
        "module_count": r.module_count,
        "anchor_count": r.anchor_count,
        "html_hash": r.html_hash,
        "failure_reasons": r.failure_reasons,
        "archive_path": None,
    }
    if artifacts_dir and r.ok:
        artifacts_dir.mkdir(parents=True, exist_ok=True)
        path = artifacts_dir / f"{r.html_hash}.html"
        path.write_text(r.html, encoding="utf-8")
        data["archive_path"] = str(path)
    return data


def build_discovery_graph(
    *,
    db: Database,
    config: Config,
    fetcher: Fetcher,
    gateway: ToolGateway,
    model: ModelClient | None = None,
    artifacts_dir: Path | None = None,
    batch_size: int = 3,
    max_steps: int = 6,
    checkpointer: Any | None = None,
):
    src = config.source  # lazy lookup by source_id

    def load_config(state: RunState) -> dict[str, Any]:
        source = src(state["source_id"])
        snapshot_id = new_id("snap")
        db.insert(
            "snapshots",
            {
                "snapshot_id": snapshot_id,
                "source_id": state["source_id"],
                "run_id": state["run_id"],
                "run_date": now_iso()[:10],
                "scope_json": jdump({"home_url": source.home_url, "pipeline": "discovery"}),
                "budget_json": jdump(state["budget"]),
                "status": "running",
                "config_snapshot_json": jdump(state["config_snapshot"]),
                "created_at": now_iso(),
                "finished_at": None,
            },
        )
        db.append_event(state["run_id"], "load_config", "run_started", {"snapshot_id": snapshot_id})
        return {
            "snapshot_id": snapshot_id,
            "frontier": [source.home_url],
            "visited": [],
            "steps": 0,
            "fetched_state_ids": [],
            "evidence_ids": [],
            "observation_ids": [],
            "errors": [],
            "phase": "running",
        }

    def fetch_frontier(state: RunState) -> dict[str, Any]:
        source = src(state["source_id"])
        frontier = list(state.get("frontier", []))
        visited = set(state.get("visited", []))
        fetched = list(state.get("fetched_state_ids", []))
        evidence_ids = list(state.get("evidence_ids", []))
        errors = list(state.get("errors", []))
        steps = int(state.get("steps", 0))
        guard = BudgetGuard(db, state["run_id"], state["budget"])

        for _ in range(batch_size):
            if not frontier or steps >= max_steps:
                break
            url = frontier.pop(0)
            if url in visited:
                continue
            try:
                guard.reserve(requests=1, agent_role="executor")
            except BudgetExceeded:
                db.append_event(state["run_id"], "fetch_frontier", "budget_stop", {"frontier_remaining": len(frontier)})
                break
            args = {"url": url, "allowed_hosts": source.allowed_hosts}
            res = call_with_approval(
                gateway, state, "fetch_frontier", "http_get", args,
                lambda a: fetch_result_to_dict(fetcher.fetch(a["url"], a["allowed_hosts"]), artifacts_dir),
                classification="external",
                rationale=f"采集栏目页面 {url}",
            )
            if res.get("rejected"):
                continue
            visited.add(url)
            steps += 1
            state_id, edges, _ = archive_fetch(db, state, res)
            fetched.append(state_id)
            if res.get("failure_reasons"):
                errors.append({"url": url, "reasons": res["failure_reasons"]})
                db.append_event(state["run_id"], "fetch_frontier", "fetch_failed", {"url": url, "reasons": res["failure_reasons"]})
                continue
            # 正式导航优先，其次正文链接；排除分页与面包屑进入主队列
            candidates = [
                e["resolved_url"]
                for e in sorted(edges, key=lambda x: 0 if x["source_type"] == "official_nav" else 1)
                if e["source_type"] in ("official_nav", "body")
                and e["resolved_url"] not in visited
                and e["resolved_url"] not in frontier
            ]
            frontier.extend(candidates[:20])
            db.append_event(state["run_id"], "fetch_frontier", "page_archived", {"state_id": state_id, "url": url, "edges": len(edges)})

        return {
            "frontier": frontier,
            "visited": list(visited),
            "steps": steps,
            "fetched_state_ids": fetched,
            "evidence_ids": evidence_ids,
            "errors": errors,
        }

    def browser_explore(state: RunState) -> dict[str, Any]:
        arm = state.get("arm", "")
        if arm not in ("B1", "B2") or not config.raw.get("browser", {}).get("enabled", False):
            return {}
        cap = int(config.raw.get("browser", {}).get("max_actions", 20))
        kwargs = dict(db=db, config=config, gateway=gateway, state=state, max_actions=cap)
        if arm == "B1":
            cli_path = Path(config.raw.get("browser", {}).get("mcp_cli", "node_modules/@playwright/mcp/cli.js"))
            if not cli_path.is_absolute():
                cli_path = Path(__file__).resolve().parents[2] / cli_path
            out = run_b1(cli_path=cli_path, **kwargs)
        else:
            out = run_b2(**kwargs)
        db.append_event(state["run_id"], "browser_explore", "browser_done", out)
        return {"browser_result": out}

    def classify_list_node(state: RunState) -> dict[str, Any]:
        observation_ids = list(state.get("observation_ids", []))
        for state_id in state.get("fetched_state_ids", []):
            row = db.one("SELECT * FROM page_states WHERE state_id=?", (state_id,))
            if not row or row["failure_reasons_json"] not in (None, "[]"):
                continue
            edges = [
                dict(e) for e in db.all("SELECT * FROM entry_edges WHERE source_state_id=?", (state_id,))
            ]
            # 文本信号：页面标题与上下文拼接的轻量近似，完整正文由归档 HTML 解析补入
            text = " ".join(e.get("context", "") for e in edges)
            scope = "all" if state.get("arm") == "D3b" else "ambiguous"
            verdict = classify_list(
                title=row["title"] or "",
                url=row["final_url"],
                text=text,
                edges=edges,
                model=model,
                use_model_on_ambiguous=(scope == "ambiguous"),
                model_scope=scope,
            )
            if verdict.get("model_used") and verdict.get("usage"):
                u = verdict["usage"]
                db.insert(
                    "model_calls",
                    {
                        "id": new_id("mcall"),
                        "run_id": state["run_id"],
                        "arm": state.get("arm"),
                        "role": "classifier",
                        "model_id": u.get("model") or "unknown",
                        "input_json": jdump({"url": row["final_url"], "title": row["title"]}),
                        "output_json": jdump({"verdict": verdict["verdict"], "rule_verdict": verdict["rule_verdict"]}),
                        "tokens": u.get("total_tokens"),
                        "cost": None,
                        "created_at": now_iso(),
                    },
                )
            evidence_rows = db.all("SELECT evidence_id FROM evidence WHERE from_state_id=?", (state_id,))
            obs_id = new_id("obs")
            db.insert(
                "position_observations",
                {
                    "obs_id": obs_id,
                    "snapshot_id": state["snapshot_id"],
                    "position_candidate_id": None,
                    "raw_parent_url": None,
                    "raw_child_url": row["final_url"],
                    "anchor_text": row["title"],
                    "breadcrumb": None,
                    "list_verdict": verdict["verdict"],
                    "rule_verdict": verdict.get("rule_verdict"),
                    "evidence_ids_json": jdump([e["evidence_id"] for e in evidence_rows[:20]]),
                    "review_status": "auto",
                    "observed_at": now_iso(),
                },
            )
            observation_ids.append(obs_id)
        db.append_event(state["run_id"], "classify_list", "classified", {"observations": len(observation_ids)})
        return {"observation_ids": observation_ids}

    def fuse_tree(state: RunState) -> dict[str, Any]:
        fused = fuse_positions(
            db,
            snapshot_id=state["snapshot_id"],
            source_id=state["source_id"],
            generator_version=VERSION,
        )
        db.append_event(
            state["run_id"],
            "fuse_tree",
            "tree_fused",
            {"tree_id": fused["tree_id"], "accepted": fused["accepted"], "contested": fused["contested"]},
        )
        return {"result": fused}

    def plan_review(state: RunState) -> dict[str, Any]:
        graph = EvidenceGraph(db, state["snapshot_id"])
        accepted = {
            p["url"] for p in db.all("SELECT url FROM column_positions WHERE source_id=?", (state["source_id"],))
        }
        conflicts = {
            url: graph.conflicts_for(url)
            for url in list(accepted)[:20]
            if graph.conflicts_for(url)
        }
        decision = interrupt(
            {
                "type": "plan_review",
                "tree": state.get("result", {}),
                "visited_count": len(state.get("visited", [])),
                "errors": state.get("errors", []),
                "frontier_remaining": len(state.get("frontier", [])),
                "coverage_gaps": graph.coverage_gaps(accepted)[:20],
                "graph_conflicts": conflicts,
                "graph_cost": graph.query_cost(),
            }
        )
        action = decision.get("action", "approve")
        if action == "probe" and decision.get("urls"):
            db.append_event(state["run_id"], "plan_review", "probe_requested", {"urls": decision["urls"]})
            return {
                "frontier": list(decision["urls"]) + list(state.get("frontier", [])),
                "phase": "running",
            }
        db.append_event(state["run_id"], "plan_review", "review_decided", {"action": action})
        return {"phase": "reviewing" if action == "approve" else "cancelled"}

    def finalize(state: RunState) -> dict[str, Any]:
        phase = state.get("phase", "completed")
        status = "completed" if phase in ("reviewing", "completed") else phase
        db.update("snapshots", "snapshot_id", state["snapshot_id"], {"status": status, "finished_at": now_iso()})
        db.update(
            "runs",
            "run_id",
            state["run_id"],
            {
                "status": status,
                "error_json": jdump(state.get("errors", [])) or None,
                "updated_at": now_iso(),
                "finished_at": now_iso(),
            },
        )
        if artifacts_dir:
            artifacts_dir.mkdir(parents=True, exist_ok=True)
            out = artifacts_dir / f"{state['run_id']}-report.json"
            out.write_text(
                json.dumps(
                    {
                        "run_id": state["run_id"],
                        "snapshot_id": state["snapshot_id"],
                        "result": state.get("result", {}),
                        "errors": state.get("errors", []),
                        "visited": state.get("visited", []),
                        "frontier_remaining": state.get("frontier", []),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        db.append_event(state["run_id"], "finalize", "run_finished", {"status": status})
        return {"phase": status}

    graph = StateGraph(RunState)
    graph.add_node("load_config", load_config)
    graph.add_node("fetch_frontier", fetch_frontier)
    graph.add_node("browser_explore", browser_explore)
    graph.add_node("classify_list", classify_list_node)
    graph.add_node("fuse_tree", fuse_tree)
    graph.add_node("plan_review", plan_review)
    graph.add_node("finalize", finalize)
    graph.add_edge(START, "load_config")
    graph.add_edge("load_config", "fetch_frontier")
    graph.add_edge("fetch_frontier", "browser_explore")
    graph.add_edge("browser_explore", "classify_list")
    graph.add_edge("classify_list", "fuse_tree")
    graph.add_edge("fuse_tree", "plan_review")
    graph.add_conditional_edges(
        "plan_review",
        lambda s: "fetch_frontier" if s.get("phase") == "running" else "finalize",
        {"fetch_frontier": "fetch_frontier", "finalize": "finalize"},
    )
    graph.add_edge("finalize", END)

    return graph.compile(checkpointer=checkpointer)
