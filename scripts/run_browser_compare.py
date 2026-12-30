from __future__ import annotations

import json
import shutil
from pathlib import Path

import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.config import load_config
from src.evaluation import run_arm
from src.runner import Runner


def main() -> None:
    root = Path(__file__).resolve().parents[2] / "experiments/browser_compare"
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    base_cfg = Path(__file__).resolve().parent.parent / "config.yaml"
    runner = Runner(base_cfg, base_dir=root, auto_approve=True)

    raw = runner.config.raw
    raw["browser"]["enabled"] = False
    runner.config.raw = raw
    b0 = run_arm(runner, arm="B0", pipeline="discovery", budget_override={"per_run_requests": 3, "per_run_actions": 0})

    raw = dict(runner.config.raw)
    raw["browser"]["enabled"] = True
    raw["browser"]["max_actions"] = 20
    runner.config.raw = raw
    b1 = run_arm(runner, arm="B1", pipeline="discovery", budget_override={"per_run_requests": 3, "per_run_actions": 20})
    import sys
    b2 = None if "--skip-b2" in sys.argv else run_arm(
        runner, arm="B2", pipeline="discovery", budget_override={"per_run_requests": 3, "per_run_actions": 20}
    )

    def urls_for(run_id: str) -> set[str]:
        snaps = [s["snapshot_id"] for s in runner.db.all("SELECT snapshot_id FROM snapshots WHERE run_id=?", (run_id,))]
        out: set[str] = set()
        for sid in snaps:
            out.update(e["resolved_url"] for e in runner.db.all("SELECT resolved_url FROM entry_edges WHERE snapshot_id=?", (sid,)))
        return out

    u0, u1 = urls_for(b0["run_id"]), urls_for(b1["run_id"])
    new_urls = sorted(u1 - u0)
    acts = runner.db.all("SELECT tool_name, target_json, duration_ms FROM browser_actions WHERE arm='B1'")
    budget = runner.db.all("SELECT channel, requests, actions FROM budget_entries")
    b2_run = runner.db.one("SELECT run_id FROM runs WHERE arm='B2' ORDER BY created_at DESC LIMIT 1")
    u2 = urls_for(b2_run["run_id"]) if b2_run else set()
    new_u2 = sorted(u2 - u0)
    report = {
        "arms": {"B0": b0["status"], "B1": b1["status"], **({"B2": b2["status"]} if b2 else {})},
        "budget": {"per_run_requests": 3, "per_run_actions": 20},
        "B0_unique_urls": len(u0),
        "B1_unique_urls": len(u1),
        "B2_unique_urls": len(u2),
        "B1_new_urls_count": len(new_urls),
        "B2_new_urls_count": len(new_u2),
        "B1_new_urls_sample": new_urls[:40],
        "B2_new_urls_sample": new_u2[:40],
        "browser_actions": acts,
        "budget_entries": budget,
        "note": "新增入口尚需人工复核是否为独立发布列表；未把浏览器动作预算算作机制收益",
    }
    (root / "browser_compare_v2.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    md = root / "browser_compare_v2.md"
    md.write_text(
        "# B0 / B1 / B2 受控对照（20 浏览器动作上限）\n\n"
        f"- B0 唯一入口 URL：{len(u0)}；B1：{len(u1)}（新增 {len(new_urls)}）；B2：{len(u2)}（新增 {len(new_u2)}）。\n"
        f"- 浏览器动作记录：{len(acts)} 条；HTTP 请求各臂上限 3。\n"
        "- 新增入口需人工复核是否为独立发布列表；浏览器机制独立贡献**未检验**。\n\n"
        "## B1 新增 URL 样本（前 40）\n\n" + ("\n".join(f"- {u}" for u in new_urls[:40]) or "（无）") +
        "\n\n## B2 新增 URL 样本（前 40）\n\n" + ("\n".join(f"- {u}" for u in new_u2[:40]) or "（无）") + "\n",
        encoding="utf-8",
    )
    print(json.dumps({k: v for k, v in report.items() if k not in ("browser_actions", "budget_entries", "B1_new_urls_sample")}, ensure_ascii=False, indent=2))
    print("report:", md)


if __name__ == "__main__":
    main()
