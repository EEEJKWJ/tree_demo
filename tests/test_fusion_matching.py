from __future__ import annotations

import shutil
from pathlib import Path

from src.db import Database, jdump, now_iso
from src.evaluation import paired_report, run_arm
from src.fusion import fuse_positions
from src.matching import match_positions
from src.runner import Runner

ROOT = Path(__file__).resolve().parent.parent
BASE = "https://www.forestry.gov.cn"


def _state(db, sid, snap, url, ok=True):
    db.insert(
        "page_states",
        {
            "state_id": sid,
            "snapshot_id": snap,
            "final_url": url,
            "status": 200 if ok else 403,
            "title": url.rstrip("/").split("/")[-1],
            "html_hash": "h",
            "text_chars": 100,
            "module_count": 1,
            "anchor_count": 1,
            "archive_path": None,
            "fetched_at": now_iso(),
            "failure_reasons_json": "[]" if ok else '["http_403"]',
        },
    )


def _edge(db, eid, snap, src, url, text, kind):
    db.insert(
        "entry_edges",
        {
            "edge_id": eid,
            "snapshot_id": snap,
            "source_state_id": src,
            "anchor_text": text,
            "href": url,
            "resolved_url": url,
            "context": text,
            "anchor_order": 1,
            "source_type": kind,
        },
    )
    db.insert(
        "evidence",
        {
            "evidence_id": eid,
            "snapshot_id": snap,
            "kind": "entry_edge",
            "from_state_id": src,
            "to_url": url,
            "snippet": text,
            "anchor_context": text,
            "breadcrumb": None,
            "list_signal": None,
            "source_group": src,
            "created_at": now_iso(),
        },
    )


def _obs(db, oid, snap, parent, child, anchor, verdict="是", breadcrumb=None):
    db.insert(
        "position_observations",
        {
            "obs_id": oid,
            "snapshot_id": snap,
            "position_candidate_id": None,
            "raw_parent_url": parent,
            "raw_child_url": child,
            "anchor_text": anchor,
            "breadcrumb": breadcrumb,
            "list_verdict": verdict,
            "evidence_ids_json": "[]",
            "review_status": "auto",
            "observed_at": now_iso(),
        },
    )


def _snap(db, sid, source="forestry", cfg="{}"):
    db.insert(
        "snapshots",
        {
            "snapshot_id": sid,
            "source_id": source,
            "run_id": "run_x",
            "run_date": "2026-12-28",
            "scope_json": "{}",
            "budget_json": "{}",
            "status": "completed",
            "config_snapshot_json": cfg,
            "created_at": now_iso(),
            "finished_at": now_iso(),
        },
    )


def test_fusion_decisive_and_multipath(tmp_path):
    db = Database(tmp_path / "f.db")
    db.init_db()
    _snap(db, "s1")
    home, a, b, child, page = (f"{BASE}/", f"{BASE}/a/", f"{BASE}/b/", f"{BASE}/child.jhtml", f"{BASE}/page/")
    for sid, url in [("st_home", home), ("st_a", a), ("st_b", b), ("st_child", child), ("st_page", page)]:
        _state(db, sid, "s1", url)
    _edge(db, "e1", "s1", "st_home", a, "栏目A", "official_nav")
    _edge(db, "e2", "s1", "st_home", b, "栏目B", "official_nav")
    _edge(db, "e3", "s1", "st_home", page, "地方动态", "official_nav")
    _edge(db, "e4", "s1", "st_a", child, "基层信息", "official_nav")
    _edge(db, "e5", "s1", "st_b", child, "基层信息", "breadcrumb")
    _edge(db, "e6", "s1", "st_b", child, "基层信息", "official_nav")
    _edge(db, "e7", "s1", "st_page", child, "基层信息", "body")
    for i, url in enumerate([a, b, page, child]):
        _obs(db, f"o{i}", "s1", home, url, "锚点")

    out = fuse_positions(db, snapshot_id="s1", source_id="forestry", generator_version="v0.3-fusion")
    assert out["accepted"] >= 4
    pos = db.one("SELECT * FROM column_positions WHERE url=?", (child,))
    assert pos is not None
    assert pos["parent_position_id"] == db.one("SELECT position_id FROM column_positions WHERE url=?", (b,))["position_id"]
    assert "decisive_breadcrumb_nav" in pos["match_basis_json"]
    assert out["entity_id"] is not None  # 同源多路径只关联，不自动合并
    assert len(db.all("SELECT * FROM trees")) == 1


def test_fusion_contested_goes_to_review(tmp_path):
    db = Database(tmp_path / "f2.db")
    db.init_db()
    _snap(db, "s1")
    home, a, b, child = f"{BASE}/", f"{BASE}/a/", f"{BASE}/b/", f"{BASE}/child.jhtml"
    for sid, url in [("st_home", home), ("st_a", a), ("st_b", b), ("st_child", child)]:
        _state(db, sid, "s1", url)
    _edge(db, "e1", "s1", "st_home", a, "栏目A", "official_nav")
    _edge(db, "e2", "s1", "st_home", b, "栏目B", "official_nav")
    _edge(db, "e3", "s1", "st_a", child, "基层信息", "official_nav")
    _edge(db, "e3b", "s1", "st_a", child, "基层信息", "breadcrumb")
    _edge(db, "e4", "s1", "st_b", child, "基层信息", "official_nav")
    _edge(db, "e4b", "s1", "st_b", child, "基层信息", "breadcrumb")
    _obs(db, "o1", "s1", home, a, "栏目A")
    _obs(db, "o2", "s1", home, b, "栏目B")
    _obs(db, "o3", "s1", a, child, "基层信息")
    _obs(db, "o4", "s1", b, child, "基层信息")

    out = fuse_positions(db, snapshot_id="s1", source_id="forestry", generator_version="v0.6-fusion")
    assert out["contested"] == 1
    assert len(db.all("SELECT * FROM review_items WHERE status='待核'")) == 1
    assert db.one("SELECT * FROM column_positions WHERE url=?", (child,)) is None


def test_body_links_are_auxiliary_only(tmp_path):
    db = Database(tmp_path / "f3.db")
    db.init_db()
    _snap(db, "s1")
    home, a, b, child = f"{BASE}/", f"{BASE}/a/", f"{BASE}/b/", f"{BASE}/child.jhtml"
    for sid, url in [("st_home", home), ("st_a", a), ("st_b", b), ("st_child", child)]:
        _state(db, sid, "s1", url)
    _edge(db, "e1", "s1", "st_home", a, "栏目A", "official_nav")
    _edge(db, "e2", "s1", "st_a", child, "基层信息", "official_nav")
    _edge(db, "e3", "s1", "st_b", child, "基层信息", "body")
    _obs(db, "o1", "s1", home, a, "栏目A")
    _obs(db, "o2", "s1", a, child, "基层信息")
    out = fuse_positions(db, snapshot_id="s1", source_id="forestry", generator_version="v0.6-fusion")
    assert out["contested"] == 0
    assert db.one("SELECT * FROM review_items") is None
    pos = db.one("SELECT * FROM column_positions WHERE url=?", (child,))
    assert "auxiliary_evidence_ids" in pos["match_basis_json"]


def test_cross_period_matching_and_change_types(tmp_path):
    db = Database(tmp_path / "m.db")
    db.init_db()
    _snap(db, "s1", cfg="{}")
    _snap(db, "s2", cfg="{}")
    home, a, c, child, old, new = (
        f"{BASE}/", f"{BASE}/a/", f"{BASE}/c/", f"{BASE}/child.jhtml",
        f"{BASE}/old.jhtml", f"{BASE}/new.jhtml",
    )
    for sid, snap, url in [
        ("st1_home", "s1", home), ("st1_a", "s1", a), ("st1_child", "s1", child), ("st1_old", "s1", old),
        ("st2_home", "s2", home), ("st2_a", "s2", a), ("st2_c", "s2", c), ("st2_child", "s2", child),
        ("st2_old", "s2", old), ("st2_new", "s2", new),
    ]:
        _state(db, sid, snap, url)

    # 基线采纳位置
    db.insert(
        "column_positions",
        {"position_id": "p_a", "source_id": "forestry", "parent_position_id": None, "path_key": "首页 > 栏目A",
         "name": "栏目A", "url": a, "first_seen": "2026-12-27", "last_seen": "2026-12-28", "status": "active",
         "match_basis_json": "{}"},
    )
    db.insert(
        "column_positions",
        {"position_id": "p_child", "source_id": "forestry", "parent_position_id": "p_a", "path_key": "首页 > 栏目A > 基层信息",
         "name": "基层信息", "url": child, "first_seen": "2026-12-27", "last_seen": "2026-12-28", "status": "active",
         "match_basis_json": "{}"},
    )
    _obs(db, "o1", "s1", home, a, "栏目A")
    db.update("position_observations", "obs_id", "o1", {"position_candidate_id": "p_a", "review_status": "accepted"})
    _obs(db, "o2", "s1", a, child, "基层信息", breadcrumb="资讯 > 基层信息")
    db.update("position_observations", "obs_id", "o2", {"position_candidate_id": "p_child", "review_status": "accepted"})
    _obs(db, "o3", "s1", a, old, "旧栏目")

    # 第二期：child 父级从 a 变为 c；old 入口撤下但可访问；new 新增
    _obs(db, "n1", "s2", home, a, "栏目A")
    _obs(db, "n2", "s2", c, child, "基层信息", breadcrumb="资讯 > 基层信息")
    _obs(db, "n3", "s2", home, new, "新栏目")

    out = match_positions(
        db,
        baseline_snapshot_id="s1",
        current_snapshot_id="s2",
        source_id="forestry",
        generator_version="v0.3-fusion",
    )
    kinds = {p["event_type"] for p in out["proposals"]}
    assert "父级迁移/链路变更" in kinds
    assert "入口撤下但可采集" in kinds
    assert "新增路径候选" in kinds
    assert len(db.all("SELECT * FROM change_events WHERE to_snapshot='s2'")) == len(out["proposals"])


def test_eval_arm_and_report(tmp_path):
    cfg = tmp_path / "config.yaml"
    shutil.copy(ROOT / "config.yaml", cfg)
    from src.fetcher import FetchResult, extract_entries

    class F:
        def fetch(self, url, allowed_hosts=None):
            html = "<html><head><title>地方动态</title></head><body><ul><li><a href='/x'>辽宁总林长令部署加强鸟类保护工作</a> 2026-12-18</li><li><a href='/y'>福建杉木良种培育获重要进展</a> 2026-12-18</li></ul><a href='/list_2'>下一页</a></body></html>"
            return FetchResult(True, url, 200, html, "地方动态", len(html), 1, len(extract_entries(html, url)[0]), "hh", [])

    r = Runner(cfg, base_dir=tmp_path, fetcher=F(), auto_approve=True)
    out = run_arm(r, arm="D3a", source_id="forestry", pipeline="discovery", budget_override={"per_run_requests": 3})
    assert out["status"] == "completed"
    rep = paired_report(r.db, source_id="forestry", base_arm="D3a", test_arm="D3b")
    assert rep["arms"]["D3a"]["runs"] == 1
    assert rep["arms"]["D3b"]["runs"] == 0
