from __future__ import annotations

import json
from typing import Any

from .db import Database, jdump, jload, new_id, now_iso


def _key3(parent: str | None, child: str | None, anchor: str | None) -> tuple[str, str, str]:
    return (parent or "", child or "", anchor or "")


def _key2(parent: str | None, child: str | None) -> tuple[str, str]:
    return (parent or "", child or "")


def match_positions(
    db: Database,
    *,
    baseline_snapshot_id: str | None,
    current_snapshot_id: str,
    source_id: str,
    generator_version: str,
) -> dict[str, Any]:
    """跨期位置编号匹配与变更分类；不能可靠匹配时并列保留候选，不强行同化。"""
    baseline = db.one("SELECT * FROM snapshots WHERE snapshot_id=?", (baseline_snapshot_id,)) if baseline_snapshot_id else None
    current = db.one("SELECT * FROM snapshots WHERE snapshot_id=?", (current_snapshot_id,))
    gen_changed = bool(
        baseline and baseline["config_snapshot_json"] != current["config_snapshot_json"]
    )

    old_obs = (
        db.all(
            "SELECT * FROM position_observations WHERE snapshot_id=?",
            (baseline_snapshot_id,),
        )
        if baseline_snapshot_id
        else []
    )
    new_obs = db.all("SELECT * FROM position_observations WHERE snapshot_id=?", (current_snapshot_id,))

    positions = {p["position_id"]: p for p in db.all("SELECT * FROM column_positions WHERE source_id=?", (source_id,))}
    fetched = {
        r["final_url"]: r
        for r in db.all("SELECT * FROM page_states WHERE snapshot_id=?", (current_snapshot_id,))
    }
    ok_urls = {u for u, r in fetched.items() if r["failure_reasons_json"] in (None, "[]")}

    new_by_key3 = {_key3(o["raw_parent_url"], o["raw_child_url"], o["anchor_text"]): o for o in new_obs}
    new_by_key2: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for o in new_obs:
        new_by_key2.setdefault(_key2(o["raw_parent_url"], o["raw_child_url"]), []).append(o)
    new_by_child: dict[str, list[dict[str, Any]]] = {}
    for o in new_obs:
        if o["raw_child_url"]:
            new_by_child.setdefault(o["raw_child_url"], []).append(o)
    new_by_parent_anchor: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for o in new_obs:
        new_by_parent_anchor.setdefault((o["raw_parent_url"] or "", o["anchor_text"] or ""), []).append(o)

    matched_new: set[str] = set()
    proposals: list[dict[str, Any]] = []

    def add_event(event_type: str, old_path: str | None, new_path: str | None,
                  old_url: str | None, new_url: str | None, evidence_ids: list[str],
                  cause_class: str, system_verdict: str, position_id: str | None = None) -> None:
        event_id = new_id("evt")
        db.insert(
            "change_events",
            {
                "event_id": event_id,
                "from_snapshot": baseline_snapshot_id,
                "to_snapshot": current_snapshot_id,
                "position_id": position_id,
                "event_type": event_type,
                "old_path": old_path,
                "new_path": new_path,
                "old_url": old_url,
                "new_url": new_url,
                "evidence_ids_json": jdump(evidence_ids),
                "cause_class": cause_class,
                "system_verdict": system_verdict,
                "review_status": "待核",
                "detected_at": now_iso(),
            },
        )
        proposals.append(
            {
                "event_id": event_id,
                "event_type": event_type,
                "old_path": old_path,
                "new_path": new_path,
                "old_url": old_url,
                "new_url": new_url,
                "cause_class": cause_class,
                "system_verdict": system_verdict,
            }
        )

    for o in old_obs:
        pos = positions.get(o["position_candidate_id"] or "")
        old_path = pos["path_key"] if pos else o["raw_child_url"]
        ev_ids = jload(o["evidence_ids_json"], [])
        k3 = _key3(o["raw_parent_url"], o["raw_child_url"], o["anchor_text"])
        k2 = _key2(o["raw_parent_url"], o["raw_child_url"])

        if k3 in new_by_key3:
            matched_new.add(new_by_key3[k3]["obs_id"])
            continue
        if k2 in new_by_key2:
            matched_new.add(new_by_key2[k2][0]["obs_id"])
            continue

        # 同址、同面包屑但父级不同 → 父级迁移/链路变更
        same_child = [
            n for n in new_by_child.get(o["raw_child_url"] or "", [])
            if o["breadcrumb"] and n["breadcrumb"] == o["breadcrumb"]
        ]
        if same_child:
            n = same_child[0]
            matched_new.add(n["obs_id"])
            add_event(
                "父级迁移/链路变更",
                f"{o['raw_parent_url'] or ''} -> {o['raw_child_url']}",
                f"{n['raw_parent_url'] or ''} -> {n['raw_child_url']}",
                o["raw_parent_url"],
                n["raw_parent_url"],
                ev_ids + jload(n["evidence_ids_json"], []),
                "推断修订" if gen_changed else "网站真变化候选",
                "旧入口确认撤下且新父级出现对应入口；需人工确认新旧对象同一",
                o["position_candidate_id"],
            )
            continue

        # 同父、同锚文本但目标地址改变 → 换链
        same_anchor = [
            n for n in new_by_parent_anchor.get((o["raw_parent_url"] or "", o["anchor_text"] or ""), [])
            if n["raw_child_url"] and n["raw_child_url"] != o["raw_child_url"]
        ]
        if same_anchor:
            n = same_anchor[0]
            matched_new.add(n["obs_id"])
            add_event(
                "目标网址变更/换链",
                o["raw_child_url"],
                n["raw_child_url"],
                o["raw_child_url"],
                n["raw_child_url"],
                ev_ids + jload(n["evidence_ids_json"], []),
                "推断修订" if gen_changed else "网站真变化候选",
                "同父同锚文本指向新地址；需对比跳转与列表身份",
                o["position_candidate_id"],
            )
            continue

        # 旧入口消失：按目标页与父页当期状态区分删除、入口撤下、采集缺抓
        child_ok = o["raw_child_url"] in ok_urls
        parent_ok = o["raw_parent_url"] in ok_urls
        if not parent_ok:
            cause = "采集缺抓"
            kind = "采集缺抓"
            verdict = "父页当期未成功采集，不能据此报栏目删除"
        elif child_ok:
            cause = "网站真变化候选"
            kind = "入口撤下但可采集"
            verdict = "旧入口消失但目标网址仍可访问；区分入口撤下与栏目下线"
        else:
            cause = "推断修订" if gen_changed else "网站真变化候选"
            kind = "删除/下线候选"
            verdict = "旧入口与目标当期均不可见；需复查后确认下线"
        add_event(
            kind,
            old_path,
            None,
            o["raw_child_url"],
            None,
            ev_ids,
            cause,
            verdict,
            o["position_candidate_id"],
        )

    for n in new_obs:
        if n["obs_id"] in matched_new:
            continue
        cause = "推断修订" if gen_changed else "网站真变化候选"
        add_event(
            "新增路径候选",
            None,
            n["raw_child_url"],
            None,
            n["raw_child_url"],
            jload(n["evidence_ids_json"], []),
            cause,
            "本期新见；需区分真实新增与上期未覆盖",
        )

    return {"proposals": proposals, "gen_changed": gen_changed}
