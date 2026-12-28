from __future__ import annotations

from typing import Any

from .runner import Runner

ARM_MATRIX = [
    {"arm": "D0", "question": "图", "implemented": False, "desc": "平铺动作与结果表（同历史、同候选、同预算）"},
    {"arm": "D1", "question": "图", "implemented": True, "desc": "D0 + 证据图 G₀ 与来源表查询（entry_sources/paths/conflicts/coverage_gaps + 与平铺表同证据代价对比）"},
    {"arm": "D2a", "question": "反馈", "implemented": False, "desc": "D1 + 原始事实"},
    {"arm": "D2b", "question": "反馈", "implemented": False, "desc": "D1 + 由事实推导的待核问题"},
    {"arm": "D2c", "question": "反馈", "implemented": False, "desc": "D1 + 直接列出未核入口清单"},
    {"arm": "D3a", "question": "模型", "implemented": True, "desc": "确定性规则判定"},
    {"arm": "D3b", "question": "模型", "implemented": "partial", "desc": "API 模型处理难例（需配置凭据，同候选/证据/动作上限）"},
    {"arm": "M0", "question": "图", "implemented": False, "desc": "路径文本 + URL 精确匹配"},
    {"arm": "M1", "question": "图", "implemented": True, "desc": "位置编号 + 入口证据 + 页面指纹 + 面包屑匹配"},
    {"arm": "M2", "question": "反馈", "implemented": True, "desc": "M1 + 疑点优先复查父页/相邻栏目/目标列表（按序去重复查，结果回写事件证据与成因）"},
    {"arm": "M3", "question": "模型", "implemented": False, "desc": "M2 + API 模型判跨期对应歧义"},
]


def run_arm(
    runner: Runner,
    *,
    arm: str,
    source_id: str = "forestry",
    pipeline: str = "discovery",
    budget_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """按指定臂跑一次并自动通过中断（用于同预算对照，不代替人工验收）。"""
    out = runner.start_run(source_id, pipeline, budget_override=budget_override, arm=arm)
    for _ in range(30):
        if out["status"] != "awaiting_review":
            return out
        intr = out["interrupt"][0].value
        kind = intr["type"]
        if kind == "approval_required":
            out = runner.resume(out["run_id"], {"decision": "approve"})
        elif kind == "plan_review":
            out = runner.resume(out["run_id"], {"action": "approve"})
        elif kind == "review_sheet":
            out = runner.resume(out["run_id"], {"reviews": {}})
        else:
            raise RuntimeError(f"unexpected interrupt: {kind}")
    raise RuntimeError("too many interrupts")


def paired_report(db, *, source_id: str = "forestry", base_arm: str, test_arm: str) -> dict[str, Any]:
    """同信源下两个对照臂的配对汇总，仅统计已记录事实，不外推效果。"""
    out: dict[str, Any] = {}
    for arm in (base_arm, test_arm):
        runs = db.all("SELECT * FROM runs WHERE source_id=? AND arm=?", (source_id, arm))
        run_ids = [r["run_id"] for r in runs]
        snap_ids = [
            s["snapshot_id"]
            for rid in run_ids
            for s in db.all("SELECT snapshot_id FROM snapshots WHERE run_id=?", (rid,))
        ]
        requests = sum(
            (r["requests"] or 0) for rid in run_ids
            for r in db.all("SELECT requests FROM budget_entries WHERE run_id=?", (rid,))
        )

        def count(sql: str, ids: list[str]) -> int:
            return sum(len(db.all(sql, (sid,))) for sid in ids)

        out[arm] = {
            "runs": len(runs),
            "statuses": [r["status"] for r in runs],
            "requests": requests,
            "observations": count("SELECT obs_id FROM position_observations WHERE snapshot_id=?", snap_ids),
            "trees": count("SELECT tree_id FROM trees WHERE snapshot_id=?", snap_ids),
            "review_items": count("SELECT item_id FROM review_items WHERE snapshot_id=?", snap_ids),
            "change_events": count("SELECT event_id FROM change_events WHERE to_snapshot=?", snap_ids),
        }
    return {"base": base_arm, "test": test_arm, "arms": out, "note": "仅事实汇总，三问独立贡献未检验"}
