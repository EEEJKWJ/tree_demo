from __future__ import annotations

import csv
import json
import re
import time
from pathlib import Path
from typing import Any

from .classifier import ModelClient, classify_list
from .credentials import resolve as resolve_credentials

DATE_RE = re.compile(r"20\d{2}-\d{1,2}-\d{1,2}")


def pseudo_edges(excerpt: str) -> list[dict[str, Any]]:
    """从盲标表给出的纯文本证据构造伪锚点，规则与模型使用同一份证据。"""
    text = (excerpt or "").strip()
    if not text or "无归档摘要" in text:
        return []
    # 在日期前切分但保留日期，避免规则丢失 dated_anchor 信号
    parts = [p.strip() for p in re.split(r"(?=20\d{2}-\d{1,2}-\d{1,2})|[。；\n]", text) if p.strip()]
    nav_like = text.startswith("首页 >") or "更多" in text or "网站地图" in text
    return [
        {
            "anchor_text": p[:80],
            "href": "",
            "resolved_url": "",
            "context": p[:200],
            "anchor_order": i,
            "source_type": "official_nav" if nav_like and i < 4 else "body",
        }
        for i, p in enumerate(parts[:30], start=1)
    ]


def load_csv(path: Path) -> list[dict[str, str]]:
    return list(csv.DictReader(path.open(encoding="utf-8-sig")))


def confusion(gold: list[str], pred: list[str], positive: str = "是") -> dict[str, int]:
    return {
        "TP": sum(1 for g, p in zip(gold, pred) if g == positive and p == positive),
        "FN": sum(1 for g, p in zip(gold, pred) if g == positive and p != positive),
        "FP": sum(1 for g, p in zip(gold, pred) if g != positive and p == positive),
        "TN": sum(1 for g, p in zip(gold, pred) if g != positive and p != positive),
    }


def evaluate(
    *,
    blind_csv: Path,
    human_csv: Path,
    key_csv: Path,
    out_dir: Path,
    run_model: bool = True,
) -> dict[str, Any]:
    blind = {r["item_id"]: r for r in load_csv(blind_csv)}
    human = {r["item_id"]: r for r in load_csv(human_csv)}
    key = {r["item_id"]: r for r in load_csv(key_csv)}
    ids = sorted(set(human) & set(blind) & set(key))
    gold = [human[i]["是否发布列表(是/否/待核)"].strip() for i in ids]

    ent_labels = ["是" if key[i]["hidden_page_type"] in ("栏目", "栏目跳转入口") else "否" for i in ids]
    rule_pred: list[str] = []
    model_pred: list[str] = []
    differences: list[dict[str, Any]] = []
    model_calls = 0
    total_tokens = 0
    started = time.monotonic()

    creds = resolve_credentials() if run_model else None
    client = ModelClient(creds.base_url, creds.api_key, creds.model) if creds else None

    for iid in ids:
        row = blind[iid]
        excerpt = row.get("归档摘要/可核验证据", "")
        edges = pseudo_edges(excerpt)
        rv = classify_list(
            title=row.get("栏目名称（标题）", ""),
            url=row.get("来源网址", ""),
            text=excerpt,
            edges=edges,
        )
        rule_pred.append(rv["verdict"])
        mp = "未执行"
        if client and client.enabled:
            packet = {
                "title": row.get("栏目名称（标题）", ""),
                "url": row.get("来源网址", ""),
                "signals": rv["signals"],
                "sample_edges": [{"text": e["anchor_text"], "type": e["source_type"], "context": e["context"][:120]} for e in edges[:12]],
                "text_head": excerpt[:800],
            }
            res = client.classify(packet)
            model_calls += 1
            total_tokens += (client.last_usage or {}).get("total_tokens") or 0
            mp = (res or {}).get("verdict", "未判")
        model_pred.append(mp)
        if rv["verdict"] != mp and client:
            differences.append(
                {
                    "item_id": iid,
                    "title": row.get("栏目名称（标题）", ""),
                    "human": human[iid]["是否发布列表(是/否/待核)"],
                    "rule": rv["verdict"],
                    "model": mp,
                    "human_reason": human[iid]["理由"],
                }
            )

    def metrics(pred: list[str]) -> dict[str, Any]:
        cm = confusion(gold, pred)
        valid = [p for p in pred if p in ("是", "否", "待核")]
        acc = sum(1 for g, p in zip(gold, pred) if g == p) / len(gold)
        return {
            "confusion": cm,
            "accuracy": round(acc, 4),
            "precision_yes": round(cm["TP"] / (cm["TP"] + cm["FP"]), 4) if cm["TP"] + cm["FP"] else None,
            "recall_yes": round(cm["TP"] / (cm["TP"] + cm["FN"]), 4) if cm["TP"] + cm["FN"] else None,
            "answered": len(valid),
            "pending": sum(1 for p in pred if p == "待核"),
        }

    report = {
        "items": len(ids),
        "gold_source": human_csv.name,
        "human_verdicts": {v: gold.count(v) for v in sorted(set(gold))},
        "human_vs_enterprise_page_type": {
            "confusion": confusion(ent_labels, gold),
            "agreement": round(sum(1 for e, g in zip(ent_labels, gold) if e == g) / len(ids), 4),
        },
        "D3a_rule_vs_human": metrics(rule_pred),
        "D3b_model_vs_human": metrics(model_pred) if client else None,
        "D3a_vs_D3b_differences": differences,
        "model_calls": model_calls,
        "model_total_tokens": total_tokens,
        "model": client.model if client else None,
        "elapsed_s": round(time.monotonic() - started, 2),
        "evidence_scope": "仅盲标表中的标题、URL 与归档摘要（伪锚点由摘要构造），无完整 DOM 或截图",
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "evaluation_v1.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report
