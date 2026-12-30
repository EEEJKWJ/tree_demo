from __future__ import annotations

import argparse
import json
from pathlib import Path

from .runner import Runner


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="tree_demo", description="栏目结构监控多 Agent 系统（本路线 v0.3）")
    p.add_argument("--config", default=str(Path(__file__).resolve().parent.parent / "config.yaml"))
    p.add_argument("--auto-approve", action="store_true", help="仅用于离线测试，跳过写操作审批")
    p.add_argument("--use-model", action="store_true", help="难例调用外部 API 模型")
    p.add_argument("--model-all", action="store_true", help="所有观测均调用 API 模型（D3b/M3 对照臂）")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init-db")
    r = sub.add_parser("run")
    r.add_argument("--source", default="forestry")
    r.add_argument("--pipeline", choices=["discovery", "monitor"], default="discovery")
    r.add_argument("--budget-requests", type=int)
    r.add_argument("--arm", default="baseline")

    res = sub.add_parser("resume")
    res.add_argument("--run-id", required=True)
    res.add_argument("--decision", required=True, help='JSON, e.g. \'{"action":"approve"}\'')

    st = sub.add_parser("status")
    st.add_argument("--run-id", required=True)
    ev = sub.add_parser("events")
    ev.add_argument("--run-id", required=True)
    sub.add_parser("approvals")
    ea = sub.add_parser("eval-arm")
    ea.add_argument("--arm", required=True)
    ea.add_argument("--source", default="forestry")
    ea.add_argument("--pipeline", choices=["discovery", "monitor"], default="discovery")
    ea.add_argument("--budget-requests", type=int)
    er = sub.add_parser("eval-report")
    er.add_argument("--base", required=True)
    er.add_argument("--test", required=True)
    er.add_argument("--source", default="forestry")
    gq = sub.add_parser("graph-query")
    gq.add_argument("--snapshot", required=True)
    gq.add_argument("--url", required=True)
    gq.add_argument("--compare", action="store_true", help="同时给出与 D0 平铺表查询的对比")
    pl = sub.add_parser("pilot")
    pl.add_argument("--requests", type=int, default=6)
    pl.add_argument("--source", default="forestry")
    pl.add_argument("--model-all", action="store_true", help="在 D3b 臂对所有观测调用 API 模型")
    sub.add_parser("model-check")
    bc = sub.add_parser("browser-arm")
    bc.add_argument("--arm", choices=["B0", "B1", "B2"], required=True)
    bc.add_argument("--requests", type=int, default=3)
    bc.add_argument("--actions", type=int, default=6)
    bc.add_argument("--source", default="forestry")
    sub.add_parser("serve")
    return p


def main() -> None:
    args = build_parser().parse_args()
    runner = Runner(
        args.config,
        auto_approve=args.auto_approve,
        use_model=(args.use_model or args.model_all),
    )
    if args.cmd == "init-db":
        print(f"db initialized: {runner.db.path}")
    elif args.cmd == "run":
        override = {"per_run_requests": args.budget_requests} if args.budget_requests else None
        out = runner.start_run(args.source, args.pipeline, budget_override=override, arm=args.arm)
        print(json.dumps(out, ensure_ascii=False, default=str, indent=2)[:4000])
    elif args.cmd == "resume":
        out = runner.resume(args.run_id, json.loads(args.decision))
        print(json.dumps(out, ensure_ascii=False, default=str, indent=2)[:4000])
    elif args.cmd == "status":
        print(json.dumps(runner.status(args.run_id), ensure_ascii=False, default=str, indent=2))
    elif args.cmd == "events":
        for row in runner.db.all("SELECT seq, node, event_type, payload_json FROM run_events WHERE run_id=? ORDER BY seq", (args.run_id,)):
            print(row["seq"], row["node"], row["event_type"], row["payload_json"][:200])
    elif args.cmd == "approvals":
        print(json.dumps(runner.pending_approvals(), ensure_ascii=False, default=str, indent=2))
    elif args.cmd == "eval-arm":
        from .evaluation import run_arm

        override = {"per_run_requests": args.budget_requests} if args.budget_requests else None
        out = run_arm(runner, arm=args.arm, source_id=args.source, pipeline=args.pipeline, budget_override=override)
        print(json.dumps({"run_id": out["run_id"], "status": out["status"], "arm": args.arm}, ensure_ascii=False, indent=2))
    elif args.cmd == "eval-report":
        from .evaluation import paired_report

        print(json.dumps(paired_report(runner.db, source_id=args.source, base_arm=args.base, test_arm=args.test), ensure_ascii=False, indent=2))
    elif args.cmd == "graph-query":
        from .graph_query import EvidenceGraph, compare_query

        if args.compare:
            print(json.dumps(compare_query(runner.db, args.snapshot, args.url), ensure_ascii=False, default=str, indent=2))
        else:
            g = EvidenceGraph(runner.db, args.snapshot)
            print(json.dumps(
                {
                    "entries": g.entry_sources_for(args.url),
                    "paths": g.paths_to(args.url),
                    "conflicts": g.conflicts_for(args.url),
                    "coverage_gaps": g.coverage_gaps()[:20],
                    "cost": g.query_cost(),
                },
                ensure_ascii=False, default=str, indent=2,
            ))
    elif args.cmd == "pilot":
        from pathlib import Path
        from .experiment import run_pilot

        report = run_pilot(
            base_config=Path(args.config),
            base_dir=Path(args.config).resolve().parent,
            requests=args.requests,
            source_id=args.source,
            use_model=args.model_all,
        )
        print(json.dumps(report, ensure_ascii=False, default=str, indent=2)[:6000])
    elif args.cmd == "model-check":
        from .credentials import resolve

        creds = resolve()
        if not creds:
            print(json.dumps({"ok": False, "reason": "no credentials in env or keychain"}, ensure_ascii=False))
        else:
            from .classifier import ModelClient

            client = ModelClient(creds.base_url, creds.api_key, creds.model)
            res = client.classify({"probe": True, "task": "reply with JSON verdict 待核 and reason 连通检查"})
            print(json.dumps(
                {"ok": bool(res), "source": creds.source, "base_url": creds.base_url,
                 "model": creds.model, "usage": client.last_usage, "verdict": (res or {}).get("verdict")},
                ensure_ascii=False, indent=2,
            ))
    elif args.cmd == "browser-arm":
        from .evaluation import run_arm

        raw = dict(runner.config.raw)
        raw.setdefault("browser", {})["enabled"] = args.arm in ("B1", "B2")
        raw["browser"]["max_actions"] = args.actions
        runner.config.raw = raw
        override = {"per_run_requests": args.requests, "per_run_actions": args.actions}
        out = run_arm(runner, arm=args.arm, source_id=args.source, pipeline="discovery", budget_override=override)
        print(json.dumps({"run_id": out["run_id"], "status": out["status"], "arm": args.arm}, ensure_ascii=False, indent=2))
    elif args.cmd == "serve":
        import uvicorn

        from .api import create_app

        uvicorn.run(create_app(runner), host="127.0.0.1", port=8765)


if __name__ == "__main__":
    main()
