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
    """方案 B 证据融合：按场景、来源依赖、冲突与结构约束裁决，争议交人工，同源多路径暂不合并。"""
    states = {r["state_id"]: r for r in db.all("SELECT * FROM page_states WHERE snapshot_id=?", (snapshot_id,))}
    edges = db.all("SELECT * FROM entry_edges WHERE snapshot_id=?", (snapshot_id,))
    obs = db.all("SELECT * FROM position_observations WHERE snapshot_id=?", (snapshot_id,))
    verdict_by_url = {o["raw_child_url"]: o["list_verdict"] for o in obs}

    # 候选父子边：来源分组按 source_state_id，避免同源派生记录重复计票
    candidates: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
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
        child_verdict = verdict_by_url.get(child_url, "待核")
        candidates[child_url][parent_url].append(
            {
                "anchor_text": e["anchor_text"],
                "source_type": e["source_type"],
                "source_group": e["source_state_id"],
                "edge_id": e["edge_id"],
                "context": e["context"],
                "child_verdict": child_verdict,
            }
        )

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

    # 按 URL 深度排序，先建浅层父节点，再建深层子节点
    ordered_children = sorted(
        candidates.keys(),
        key=lambda u: (u.rstrip("/").count("/"), u),
    )
    for child_url in ordered_children:
        parent_map = candidates[child_url]
        if len(parent_map) == 1:
            parent_url, items = next(iter(parent_map.items()))
            decision = "single_parent"
        else:
            # 寻找唯一同时具备位置栏与正式导航支持、且来源组独立的父级
            strong = {}
            for parent_url, items in parent_map.items():
                groups = {i["source_group"] for i in items}
                kinds = {i["source_type"] for i in items}
                if "breadcrumb" in kinds and "official_nav" in kinds and len(groups) >= 1:
                    strong[parent_url] = (len(groups), EVIDENCE_RANK["breadcrumb"] + EVIDENCE_RANK["official_nav"])
            if len(strong) == 1:
                parent_url = next(iter(strong))
                items = parent_map[parent_url]
                decision = "decisive_breadcrumb_nav"
            else:
                conflict = {
                    "child_url": child_url,
                    "candidate_parents": [
                        {
                            "parent_url": p,
                            "kinds": sorted({i["source_type"] for i in its}),
                            "source_groups": sorted({i["source_group"] for i in its}),
                            "evidence_ids": [i["edge_id"] for i in its[:10]],
                        }
                        for p, its in sorted(parent_map.items())
                    ],
                    "reason": "多个父级证据并存且无唯一决定性证据，按方案 B 交人工裁决",
                }
                contested.append(conflict)
                db.insert(
                    "review_items",
                    {
                        "item_id": new_id("rev"),
                        "snapshot_id": snapshot_id,
                        "child_url": child_url,
                        "candidate_parents_json": jdump(conflict["candidate_parents"]),
                        "conflict_reason": conflict["reason"],
                        "status": "待核",
                        "decision": None,
                        "created_at": now_iso(),
                    },
                )
                continue

        if child_url in by_url or _creates_cycle(positions, child_url, parent_url):
            conflict = {
                "child_url": child_url,
                "candidate_parents": [
                    {"parent_url": parent_url, "kinds": sorted({i["source_type"] for i in items})}
                ],
                "reason": "同址多路径或成环约束，保留候选交人工",
            }
            contested.append(conflict)
            db.insert(
                "review_items",
                {
                    "item_id": new_id("rev"),
                    "snapshot_id": snapshot_id,
                    "child_url": child_url,
                    "candidate_parents_json": jdump(conflict["candidate_parents"]),
                    "conflict_reason": conflict["reason"],
                    "status": "待核",
                    "decision": None,
                    "created_at": now_iso(),
                },
            )
            continue

        pos_id = new_id("pos")
        name = next((i["anchor_text"] for i in items if i["anchor_text"]), None) or child_url.rstrip("/").split("/")[-1]
        parent_pos_id = by_url.get(parent_url)
        evidence_ids = [i["edge_id"] for i in items]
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
                    "evidence_ids": evidence_ids,
                    "source_groups": sorted({i["source_group"] for i in items}),
                }
            ),
        }
        positions[pos_id] = record
        by_url[child_url] = pos_id
        record["path_key"] = _path_of(positions, pos_id)
        accepted.append(record)
        db.insert(
            "column_positions",
            {k: v for k, v in record.items() if k != "parent_url"},
        )

    # 同源多路径：只建疑似同源实体关联，不自动合并位置
    multi_path_urls = [u for u, m in candidates.items() if len(m) > 1]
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
