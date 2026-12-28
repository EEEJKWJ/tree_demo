from __future__ import annotations

import shutil
from pathlib import Path

from src.db import Database, jdump, now_iso
from src.fetcher import FetchResult, extract_entries
from src.gateway import ToolGateway
from src.graph_query import EvidenceGraph, compare_query
from src.recheck import recheck_suspects
from src.runner import Runner

ROOT = Path(__file__).resolve().parent.parent
BASE = "https://www.forestry.gov.cn"
HOME, A, B, CHILD, WEAK, FAIL = (f"{BASE}/", f"{BASE}/a/", f"{BASE}/b/", f"{BASE}/child.jhtml", f"{BASE}/weak.jhtml", f"{BASE}/fail.jhtml")


def _seed(db: Database, snap: str):
    db.insert("snapshots", {
        "snapshot_id": snap, "source_id": "forestry", "run_id": "run_g", "run_date": "2026-12-28",
        "scope_json": "{}", "budget_json": "{}", "status": "completed", "config_snapshot_json": "{}",
        "created_at": now_iso(), "finished_at": now_iso(),
    })
    rows = [("st_home", HOME, "[]"), ("st_a", A, "[]"), ("st_b", B, "[]"),
            ("st_child", CHILD, "[]"), ("st_weak", WEAK, "[]"), ("st_fail", FAIL, '["http_403"]')]
    for sid, url, reasons in rows:
        db.insert("page_states", {
            "state_id": sid, "snapshot_id": snap, "final_url": url, "status": 403 if reasons != "[]" else 200,
            "title": url, "html_hash": "h", "text_chars": 100, "module_count": 1, "anchor_count": 1,
            "archive_path": None, "fetched_at": now_iso(), "failure_reasons_json": reasons,
        })
    edges = [
        ("e1", "st_home", A, "栏目A", "official_nav"),
        ("e2", "st_home", B, "栏目B", "official_nav"),
        ("e3", "st_a", CHILD, "基层信息", "official_nav"),
        ("e4", "st_b", CHILD, "基层信息", "breadcrumb"),
        ("e5", "st_home", WEAK, "推荐链接", "body"),
    ]
    for eid, src, url, text, kind in edges:
        db.insert("entry_edges", {
            "edge_id": eid, "snapshot_id": snap, "source_state_id": src, "anchor_text": text,
            "href": url, "resolved_url": url, "context": text, "anchor_order": 1, "source_type": kind,
        })
        db.insert("evidence", {
            "evidence_id": eid, "snapshot_id": snap, "kind": "entry_edge", "from_state_id": src,
            "to_url": url, "snippet": text, "anchor_context": text, "breadcrumb": None,
            "list_signal": None, "source_group": src, "created_at": now_iso(),
        })
    db.insert("position_observations", {
        "obs_id": "o1", "snapshot_id": snap, "position_candidate_id": None,
        "raw_parent_url": A, "raw_child_url": CHILD, "anchor_text": "基层信息", "breadcrumb": "资讯 > 基层信息",
        "list_verdict": "是", "evidence_ids_json": '["e3"]', "review_status": "accepted", "observed_at": now_iso(),
    })


def test_d1_graph_query_and_flat_compare(tmp_path):
    db = Database(tmp_path / "g.db")
    db.init_db()
    _seed(db, "s1")
    g = EvidenceGraph(db, "s1")
    entries = g.entry_sources_for(CHILD)
    assert len(entries) == 2
    assert len({e["source_group"] for e in entries}) == 2
    paths = g.paths_to(CHILD)
    assert len(paths) == 2
    conflicts = g.conflicts_for(CHILD)
    assert len(conflicts) == 2
    gaps = g.coverage_gaps({CHILD})
    assert any(x["kind"] == "failed_state" for x in gaps)
    assert any(x["kind"] == "weak_evidence_only" for x in gaps)
    cmp = compare_query(db, "s1", CHILD)
    assert cmp["results_equal"] is True
    assert cmp["graph_result_count"] == cmp["flat_result_count"] == 2
    assert cmp["graph_built_scan"]["edges"] == 5
    assert cmp["flat_scan"]["edge_rows"] == 5


class RecheckFetcher:
    def __init__(self, pages: dict[str, str]):
        self.pages = pages
        self.calls = []

    def fetch(self, url, allowed_hosts=None):
        self.calls.append(url)
        html = self.pages.get(url, "<html><head><title>空</title></head><body>无</body></html>")
        return FetchResult(True, url, 200, html, "复查页", len(html), 1, len(extract_entries(html, url)[0]), "hh", [])


def test_m2_recheck_entry_removed_but_target_ok(tmp_path):
    cfg = tmp_path / "config.yaml"
    shutil.copy(ROOT / "config.yaml", cfg)
    from src.config import load_config
    from src.runner import Runner
    config = load_config(cfg)
    r = Runner(cfg, base_dir=tmp_path, fetcher=RecheckFetcher({}), auto_approve=True)
    db = r.db
    _seed(db, "s1")
    db.insert("change_events", {
        "event_id": "ev1", "from_snapshot": "s1", "to_snapshot": "s2", "position_id": None,
        "event_type": "疑似删除或采集缺抓", "old_path": f"{A} -> {CHILD}", "new_path": None,
        "old_url": CHILD, "new_url": None, "evidence_ids_json": '["e3"]',
        "cause_class": "待核实", "system_verdict": "上期有、本期无", "review_status": "待核",
        "detected_at": now_iso(),
    })
    # 父页复查：不含 child 链接；目标页复查：仍 200
    fetcher = RecheckFetcher({
        A: "<html><head><title>栏目A</title></head><body><a href='/b/'>栏目B</a></body></html>",
        CHILD: "<html><head><title>基层信息</title></head><body><ul><li><a href='/x'>文章一</a> 2026-12-18</li></ul></body></html>",
    })
    state = {"run_id": "run_m2", "snapshot_id": "s2", "baseline_snapshot_id": "s1",
             "source_id": "forestry", "budget": {"per_run_requests": 10}}
    out = recheck_suspects(
        db=db, config=config, fetcher=fetcher, gateway=ToolGateway(db, config, auto_approve=True),
        state=state, max_rechecks=4,
    )
    assert out["updated_events"] == 1
    ev = db.one("SELECT * FROM change_events WHERE event_id='ev1'")
    assert ev["event_type"] == "入口撤下但可采集"
    assert ev["cause_class"] == "网站真变化候选"
    assert "父页复查确认旧入口撤下" in ev["system_verdict"]
    import json
    assert len(json.loads(ev["evidence_ids_json"])) > 1
