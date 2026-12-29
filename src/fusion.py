from __future__ import annotations

from collections import defaultdict
from typing import Any

from .db import Database, jdump, new_id, now_iso


EVIDENCE_RANK = {"breadcrumb": 3, "official_nav": 2, "body": 1}


def _path_of(positions: dict[str, dict[str, Any]], pos_id: str) -> str:
    parts: list[str] = []
    seen: set[str] = set()
    cur = pos_id
    while cur and cur in positions and cur not in seen:
        seen.add(cur)
        parts.append(positions[cur]["name"] or positions[cur]["url"] or cur)
        cur = positions[cur].get("parent_position_id") or ""
    return " > ".join(reversed(parts))


def _creates_cycle(positions: dict[str, dict[str, Any]], child_url: str, parent_url: str) -> bool:
    """若 parent_url 是 child_url 的后代，则挂到 parent_url 会形成环。"""
    cur = parent_url
    seen: set[str] = set()
    by_url = {p["url"]: p["position_id"] for p in positions.values() if p.get("url")}
    while cur and cur not in seen:
        if cur == child_url:
            return True
        seen.add(cur)
        pos = positions.get(by_url.get(cur, ""))
        cur = (pos or {}).get("parent_url") or ""
    return False


def fuse_positions(
    db: Database,
    *,
    snapshot_id: str,
    source_id: str,
    generator_version: str,
) -> dict[str, Any]:
    """方案 B 证据融合：仅正式导航/位置栏参与父子裁决，正文链接只作辅助证据与同源关联；
    按来源组、冲突与结构约束裁决，争议交人工，同源多路径暂不合并。"""
    states = {r["state_id"]: r for r in db.all("SELECT * FROM page_states WHERE snapshot_id=?", (snapshot_id,))}
    edges = db.all("SELECT * FROM entry_edges WHERE snapshot_id=?", (snapshot_id,))
    obs = db.all("SELECT * FROM position_observations WHERE snapshot_id=?", (snapshot_id,))
    verdict_by_url = {o["raw_child_url"]: o["list_verdict"] for o in obs}

    # 正式导航与位置栏是父子路径的结构证据；正文链接仅作辅助证据与同源关联，
    # 不单独制造父级冲突（v0.6 收紧规则，回应小试中 142 条待核冲突的负结果）。
    candidates: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    auxiliary: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for e in edges:
        if e["source_type"] not in ("official_nav", "breadcrumb", "body"):
            continue
        src = states.get(e["source_state_id"])
        if not src or src["failure_reasons_json"] not in (None, "[]"):
            continue
        parent_url = src["final_url"]
        child_url = e["resolved_url"]
        if parent_url == child_url:
            continue
        rec = {
            "anchor_text": e["anchor_text"],
            "source_type": e["source_type"],
            "source_group": e["source_state_id"],
            "edge_id": e["edge_id"],
            "context": e["context"],
            "child_verdict": verdict_by_url.get(child_url, "待核"),
        }
        if e["source_type"] == "body":
            auxiliary[child_url].append(rec)
        else:
            candidates[child_url][parent_url].append(rec)

    # 同一来源页（source_group）内的重复入口（如顶部导航 + 页脚导航）合并为一条最强证据，
    # 不制造跨来源冲突；跨来源页的父级分歧才进入方案 B 裁决。
    for child_url, parent_map in list(candidates.items()):
        by_group: dict[str, list[tuple[str, list[dict[str, Any]]]]] = defaultdict(list)
        for parent_url, items in parent_map.items():
            for g in {i["source_group"] for i in items}:
                by_group[g].append((parent_url, items))
        collapsed: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for _g, pairs in by_group.items():
            best_parent, best_items = max(
                pairs,
                key=lambda x: max(EVIDENCE_RANK.get(i["source_type"], 0) for i in x[1]),
            )
            collapsed[best_parent].extend(best_items)
        candidates[child_url] = dict(collapsed)

    accepted: list[dict[str, Any]] = []
    contested: list[dict[str, Any]] = []
    positions: dict[str, dict[str, Any]] = {}
    by_url: dict[str, str] = {}
    by_pair: dict[tuple[str, str], str] = {}
    accepted_parents_by_url: dict[str, set[str]] = defaultdict(set)

    def add_review_item(child_url: str, parents: list[dict[str, Any]], reason: str) -> None:
        contested.append({"child_url": child_url, "candidate_parents": parents, "reason": reason})
        db.insert(
            "review_items",
            {
                "item_id": new_id("rev"),
                "snapshot_id": snapshot_id,
                "child_url": child_url,
                "candidate_parents_json": jdump(parents),
                "conflict_reason": reason,
                "status": "待核",
                "decision": None,
                "created_at": now_iso(),
            },
        )

    # 按 URL 深度排序，先建浅层父节点，再建深层子节点
    ordered_children = sorted(
        candidates.keys(),
        key=lambda u: (u.rstrip("/").count("/"), u),
    )
    for child_url in ordered_children:
        parent_map = candidates[child_url]
        decisive = {
            p: its for p, its in parent_map.items()
            if {"breadcrumb", "official_nav"} <= {i["source_type"] for i in its}
        }

        # 采纳路径：唯一决定性父级 + 来自不同来源页的正式导航多路径（企业口径暂不去重）；
        # 仅当多个父级都具备「位置栏+正式导航」这一语义冲突时才交人工。
        if len(decisive) >= 2:
            add_review_item(
                child_url,
                [
                    {
                        "parent_url": p,
                        "kinds": sorted({i["source_type"] for i in its}),
                        "source_groups": sorted({i["source_group"] for i in its}),
                        "evidence_ids": [i["edge_id"] for i in its[:10]],
                    }
                    for p, its in sorted(decisive.items())
                ],
                "多个父级同时具备位置栏与正式导航的语义证据，按方案 B 交人工裁决",
            )
            continue

        if decisive:
            chosen = [(p, its, "decisive_breadcrumb_nav") for p, its in decisive.items()]
            decisive_groups = {i["source_group"] for i in next(iter(decisive.values()))}
            for p, its in parent_map.items():
                if p in decisive:
                    continue
                if all(i["source_type"] == "official_nav" and i["source_group"] not in decisive_groups for i in its):
                    chosen.append((p, its, "secondary_official_nav"))
        elif len(parent_map) == 1:
            p, its = next(iter(parent_map.items()))
            chosen = [(p, its, "single_parent")]
        elif all(any(i["source_type"] == "official_nav" for i in its) for its in parent_map.values()):
            chosen = [(p, its, "multi_path_official_nav") for p, its in sorted(parent_map.items())]
        else:
            add_review_item(
                child_url,
                [
                    {
                        "parent_url": p,
                        "kinds": sorted({i["source_type"] for i in its}),
                        "source_groups": sorted({i["source_group"] for i in its}),
                        "evidence_ids": [i["edge_id"] for i in its[:10]],
                    }
                    for p, its in sorted(parent_map.items())
                ],
                "多个父级证据并存且无唯一结构证据，按方案 B 交人工裁决",
            )
            continue

        for parent_url, items, decision in chosen[:3]:
            if (parent_url, child_url) in by_pair or _creates_cycle(positions, child_url, parent_url):
                continue
            pos_id = new_id("pos")
            name = next((i["anchor_text"] for i in items if i["anchor_text"]), None) or child_url.rstrip("/").split("/")[-1]
            parent_pos_id = by_url.get(parent_url)
            record = {
                "position_id": pos_id,
                "source_id": source_id,
                "parent_position_id": parent_pos_id,
                "parent_url": parent_url,
                "path_key": "",
                "name": name,
                "url": child_url,
                "first_seen": now_iso(),
                "last_seen": now_iso(),
                "status": "active",
                "match_basis_json": jdump(
                    {
                        "rule": decision,
                        "evidence_ids": [i["edge_id"] for i in items],
                        "source_groups": sorted({i["source_group"] for i in items}),
                        "auxiliary_evidence_ids": [i["edge_id"] for i in auxiliary.get(child_url, [])[:10]],
                    }
                ),
            }
            accepted_parents_by_url[child_url].add(parent_url)
            positions[pos_id] = record
            by_pair[(parent_url, child_url)] = pos_id
            by_url.setdefault(child_url, pos_id)
            record["path_key"] = _path_of(positions, pos_id)
            accepted.append(record)
            db.insert("column_positions", {k: v for k, v in record.items() if k != "parent_url"})

    # 同源多路径：只针对已采纳的结构父子路径建疑似同源实体关联，不自动合并位置
    multi_path_urls = [u for u, ps in accepted_parents_by_url.items() if len(ps) > 1]
    entity_id = None
    if multi_path_urls:
        entity_id = new_id("ent")
        db.insert(
            "column_entities",
            {
                "entity_id": entity_id,
                "cluster_note": jdump({"note": "同源候选，按企业口径暂不去重", "urls": multi_path_urls}),
                "created_at": now_iso(),
            },
        )

    # 回写观测的采纳位置与复核状态
    accepted_by_url = {r["url"]: r["position_id"] for r in accepted}
    for o in obs:
        pid = accepted_by_url.get(o["raw_child_url"])
        if pid:
            db.update(
                "position_observations",
                "obs_id",
                o["obs_id"],
                {"position_candidate_id": pid, "review_status": "accepted"},
            )
        elif o["raw_child_url"] in {c["child_url"] for c in contested}:
            db.update("position_observations", "obs_id", o["obs_id"], {"review_status": "待核"})

    accepted_tree_ids = [
        o["obs_id"] for o in obs if o["raw_child_url"] in accepted_by_url
    ]
    tree_id = new_id("tree")
    db.insert(
        "trees",
        {
            "tree_id": tree_id,
            "snapshot_id": snapshot_id,
            "accepted_observation_ids_json": jdump(accepted_tree_ids),
            "generator_version": generator_version,
            "created_at": now_iso(),
        },
    )
    return {
        "tree_id": tree_id,
        "generator_version": generator_version,
        "accepted": len(accepted),
        "contested": len(contested),
        "entity_id": entity_id,
        "review_items": contested,
    }
