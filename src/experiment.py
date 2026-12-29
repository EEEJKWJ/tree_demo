from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .config import load_config
from .db import now_iso
from .evaluation import ARM_MATRIX, paired_report, run_arm
from .graph_query import compare_query
from .runner import Runner


def make_pilot_config(base_config: Path, out_config: Path, *, requests: int) -> None:
    """受控实验配置：仅允许目标信源、关闭交互写审批、设请求上限，不改生产 config.yaml。"""
    raw = load_config(base_config).raw
    raw["policies"]["write_approval"] = False
    raw["policies"]["external_approval"] = False
    raw["models"]["budget"]["per_run_requests"] = requests
    raw["models"]["budget"]["per_source_daily_requests"] = requests * 6
    out_config.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")


def _run_summary(db, run_id: str) -> dict[str, Any]:
    run = db.one("SELECT * FROM runs WHERE run_id=?", (run_id,))
    snap = db.one("SELECT * FROM snapshots WHERE run_id=? ORDER BY created_at DESC LIMIT 1", (run_id,))
    sid = snap["snapshot_id"] if snap else None
    if not sid:
        return {"run_id": run_id, "status": run["status"], "snapshot_id": None}
    obs = db.all("SELECT list_verdict FROM position_observations WHERE snapshot_id=?", (sid,))
    changes = db.all("SELECT event_type, cause_class FROM change_events WHERE to_snapshot=?", (sid,))
    events = db.all("SELECT event_type FROM run_events WHERE run_id=?", (run_id,))
    return {
        "run_id": run_id,
        "arm": run["arm"],
        "pipeline": run["pipeline"],
        "status": run["status"],
        "snapshot_id": sid,
        "requests": sum(r["requests"] or 0 for r in db.all("SELECT requests FROM budget_entries WHERE run_id=?", (run_id,))),
        "page_states": len(db.all("SELECT state_id FROM page_states WHERE snapshot_id=?", (sid,))),
        "edges": len(db.all("SELECT edge_id FROM entry_edges WHERE snapshot_id=?", (sid,))),
        "evidence": len(db.all("SELECT evidence_id FROM evidence WHERE snapshot_id=?", (sid,))),
        "observations": len(obs),
        "verdicts": {v: sum(1 for o in obs if o["list_verdict"] == v) for v in ("是", "否", "待核")},
        "change_events": len(changes),
        "change_types": {t: sum(1 for c in changes if c["event_type"] == t) for t in {c["event_type"] for c in changes}},
        "recheck_done": sum(1 for e in events if e["event_type"] == "recheck_done"),
    }


def run_pilot(
    *,
    base_config: Path,
    base_dir: Path,
    requests: int = 6,
    source_id: str = "forestry",
    use_model: bool = False,
) -> dict[str, Any]:
    """同预算、同解析版本的受控小试；只记录事实与负结果，不推断独立贡献。"""
    pilot_dir = base_dir / "pilot"
    pilot_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = pilot_dir / "config.pilot.yaml"
    make_pilot_config(base_config, cfg_path, requests=requests)
    runner = Runner(cfg_path, base_dir=pilot_dir, auto_approve=True, use_model=use_model)
    budget = {"per_run_requests": requests}

    d3a = run_arm(runner, arm="D3a", source_id=source_id, pipeline="discovery", budget_override=budget)
    d1 = run_arm(runner, arm="D1", source_id=source_id, pipeline="discovery", budget_override=budget)
    d3b = run_arm(runner, arm="D3b", source_id=source_id, pipeline="discovery", budget_override=budget) if use_model else None

    first = runner.db.one("SELECT snapshot_id FROM snapshots WHERE run_id=?", (d1["run_id"],))
    target = None
    if first:
        accepted = runner.db.all(
            "SELECT raw_child_url FROM position_observations WHERE snapshot_id=? AND list_verdict='是' LIMIT 1",
            (first["snapshot_id"],),
        )
        if accepted:
            target = accepted[0]["raw_child_url"]
    qcmp = compare_query(runner.db, first["snapshot_id"], target) if target else None

    m1 = run_arm(runner, arm="M1", source_id=source_id, pipeline="monitor", budget_override=budget)
    m2 = run_arm(runner, arm="M2", source_id=source_id, pipeline="monitor", budget_override=budget)

    report = {
        "timestamp": now_iso(),
        "source_id": source_id,
        "config": "config.pilot.yaml（write_approval=false，仅本机受控实验）",
        "budget_per_run_requests": requests,
        "runs": {
            "D3a": _run_summary(runner.db, d3a["run_id"]),
            "D1": _run_summary(runner.db, d1["run_id"]),
            "M1": _run_summary(runner.db, m1["run_id"]),
            "M2": _run_summary(runner.db, m2["run_id"]),
            **({"D3b": _run_summary(runner.db, d3b["run_id"])} if d3b else {}),
        },
        "credentials_source": runner.credentials_source,
        "model_calls": runner.db.all(
            "SELECT arm, role, model_id, tokens, output_json FROM model_calls ORDER BY created_at"
        ),
        "d0_vs_d1_query": qcmp,
        "paired_facts": paired_report(runner.db, source_id=source_id, base_arm="D3a", test_arm="D1"),
        "rule_vs_model_paired": (
            paired_report(runner.db, source_id=source_id, base_arm="D3a", test_arm="D3b") if d3b else None
        ),
        "arm_matrix": ARM_MATRIX,
        "conclusions": {
            "图": "未检验：仅有同证据下 D0 平铺表与 D1 图查询结果一致性/扫描代价事实，无标注真值",
            "反馈": "未检验：M2 复查路径已执行，但无已核实变化/未变样例与人工复核量基准",
            "模型": (
                "已执行 D3b 配对，仅记录判定差异、token 与成本事实；独立贡献仍待人工复核样本检验"
                if d3b else "未执行：D3b 需配置 API 凭据；本轮仅确定性规则 D3a"
            ),
        },
    }
    out = pilot_dir / f"pilot_{now_iso()[:19].replace(':', '-')}.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    report["report_path"] = str(out)
    return report
