from __future__ import annotations

from collections import defaultdict, deque
from typing import Any
from urllib.parse import urlparse

from .db import Database, jdump, jload


class EvidenceGraph:
    """G₀ 查询视图：以 page_states / entry_edges / evidence 构建，保留来源分组与证据 ID。"""

    def __init__(self, db: Database, snapshot_id: str):
        self.db = db
        self.snapshot_id = snapshot_id
        state_rows = db.all("SELECT * FROM page_states WHERE snapshot_id=?", (snapshot_id,))
        self.states_by_id = {r["state_id"]: r for r in state_rows}
        self.states = {r["final_url"]: r for r in state_rows}
        self.edges = db.all("SELECT * FROM entry_edges WHERE snapshot_id=?", (snapshot_id,))
        self.evidence = {r["evidence_id"]: r for r in db.all("SELECT * FROM evidence WHERE snapshot_id=?", (snapshot_id,))}
        self.observations = db.all("SELECT * FROM position_observations WHERE snapshot_id=?", (snapshot_id,))
        self.out: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self.inbound: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for e in self.edges:
            src = self.states_by_id.get(e["source_state_id"])
            if not src:
                continue
            rec = {
                "parent_url": src["final_url"],
                "child_url": e["resolved_url"],
                "anchor_text": e["anchor_text"],
                "source_type": e["source_type"],
                "source_group": e["source_state_id"],
                "evidence_id": e["edge_id"],
                "context": e["context"],
            }
            self.out[src["final_url"]].append(rec)
            self.inbound[e["resolved_url"]].append(rec)

    def entry_sources_for(self, target_url: str) -> list[dict[str, Any]]:
        """同一目标的所有可见来源入口；按来源组保留，不合并。"""
        return self.inbound.get(target_url, [])

    def paths_to(self, target_url: str, root_url: str | None = None, max_depth: int = 5) -> list[dict[str, Any]]:
        """从首页（或指定根）到目标的不同入口路径，按来源组去重，保留多路径。"""
        if root_url:
            roots = [root_url]
        else:
            roots = [u for u in self.states if urlparse(u).path in ("", "/")]
            if not roots:
                roots = [min(self.states, key=lambda u: len(urlparse(u).path))]
        results: list[dict[str, Any]] = []
        seen: set[tuple[str, ...]] = set()
        for root in roots:
            queue: deque[tuple[str, list[str], list[str], list[str]]] = deque([(root, [root], [], [])])
            while queue:
                cur, path, ev_ids, groups = queue.popleft()
                if cur == target_url:
                    key = tuple(path)
                    if key not in seen:
                        seen.add(key)
                        results.append({"path": path, "evidence_ids": ev_ids, "source_groups": groups})
                    continue
                if len(path) > max_depth:
                    continue
                for e in self.out.get(cur, []):
                    nxt = e["child_url"]
                    if nxt in path:
                        continue
                    queue.append((nxt, path + [nxt], ev_ids + [e["evidence_id"]], groups + [e["source_group"]]))
        return results

    def conflicts_for(self, child_url: str) -> list[dict[str, Any]]:
        """同址多父级且来源组/证据类型不一致的候选冲突。"""
        parents: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for e in self.inbound.get(child_url, []):
            if e["source_type"] in ("official_nav", "breadcrumb", "body"):
                parents[e["parent_url"]].append(e)
        if len(parents) <= 1:
            return []
        return [
            {
                "parent_url": p,
                "source_groups": sorted({e["source_group"] for e in its}),
                "source_types": sorted({e["source_type"] for e in its}),
                "evidence_ids": [e["evidence_id"] for e in its],
            }
            for p, its in sorted(parents.items())
        ]

    def siblings_of(self, url: str) -> list[str]:
        return sorted({
            e["child_url"]
            for p in self.inbound.get(url, [])
            for e in self.out.get(p["parent_url"], [])
            if e["child_url"] != url
        })

    def coverage_gaps(self, accepted_urls: set[str] | None = None) -> list[dict[str, Any]]:
        """未采纳观测、失败状态、仅弱证据入口，用于停止前查漏。"""
        verdicts = {o["raw_child_url"]: o["list_verdict"] for o in self.observations}
        gaps: list[dict[str, Any]] = []
        for url, row in self.states.items():
            reasons = jload(row["failure_reasons_json"], [])
            if reasons:
                gaps.append({"url": url, "kind": "failed_state", "reason": reasons})
            elif verdicts.get(url) == "待核":
                gaps.append({"url": url, "kind": "undecided", "reason": "发布列表判定待核"})
        for url, edges in self.inbound.items():
            if accepted_urls is not None and url in accepted_urls:
                continue
            if edges and all(e["source_type"] in ("body", "pagination") for e in edges):
                gaps.append({"url": url, "kind": "weak_evidence_only", "reason": "仅正文或分页入口"})
        return gaps

    def query_cost(self) -> dict[str, int]:
        return {
            "states": len(self.states),
            "edges": len(self.edges),
            "evidence": len(self.evidence),
            "observations": len(self.observations),
        }


def flat_table_entry_sources(db: Database, snapshot_id: str, target_url: str) -> list[dict[str, Any]]:
    """D0 最简单对照：直接从 entry_edges 平铺表按目标网址查询。"""
    rows = db.all(
        "SELECT e.*, s.final_url AS source_url FROM entry_edges e JOIN page_states s ON e.source_state_id=s.state_id "
        "WHERE e.snapshot_id=? AND e.resolved_url=?",
        (snapshot_id, target_url),
    )
    return [
        {
            "parent_url": r["source_url"],
            "child_url": r["resolved_url"],
            "anchor_text": r["anchor_text"],
            "source_type": r["source_type"],
            "source_group": r["source_state_id"],
            "evidence_id": r["edge_id"],
            "context": r["context"],
        }
        for r in rows
    ]


def compare_query(db: Database, snapshot_id: str, target_url: str) -> dict[str, Any]:
    """同证据下比较图查询与平铺表查询的结果一致性与扫描代价。"""
    graph = EvidenceGraph(db, snapshot_id)
    g_res = graph.entry_sources_for(target_url)
    flat_res = flat_table_entry_sources(db, snapshot_id, target_url)
    g_key = sorted((r["parent_url"], r["evidence_id"], r["source_type"]) for r in g_res)
    f_key = sorted((r["parent_url"], r["evidence_id"], r["source_type"]) for r in flat_res)
    return {
        "target_url": target_url,
        "graph_result_count": len(g_res),
        "flat_result_count": len(flat_res),
        "results_equal": g_key == f_key,
        "graph_built_scan": graph.query_cost(),
        "flat_scan": {"edge_rows": len(db.all("SELECT edge_id FROM entry_edges WHERE snapshot_id=?", (snapshot_id,)))},
        "graph_paths": graph.paths_to(target_url),
        "graph_conflicts": graph.conflicts_for(target_url),
        "note": "仅查询与代价对比；准确性增益未检验",
    }
