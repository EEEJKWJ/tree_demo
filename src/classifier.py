from __future__ import annotations

from typing import Any

from .fetcher import list_signals


class ModelClient:
    """OpenAI 兼容 API 的可选客户端；无凭据时不调用。"""

    def __init__(self, base_url: str | None, api_key: str | None, model: str):
        self.base_url = base_url
        self.api_key = api_key
        self.model = model

    @property
    def enabled(self) -> bool:
        return bool(self.base_url and self.api_key)

    last_usage: dict[str, Any] | None = None

    def classify(self, packet: dict[str, Any]) -> dict[str, Any] | None:
        if not self.enabled:
            return None
        import httpx

        url = self.base_url.rstrip("/") + "/chat/completions"
        prompt = (
            "你是政企网站栏目核验器。只根据给定证据判断本页是否为「发布列表」："
            "列表只要有信息发布、一条也算；单篇正文、首页/多栏目聚合页、搜索/登录/咨询/办事页面不算；"
            "空结果或未加载返回待核。列出最多12个标题与上下文，无法确认时返回待核。"
            "只输出 JSON：{\"verdict\":\"是|否|待核\",\"reason\":\"...\",\"entity_group\":\"...\"}"
        )
        try:
            resp = httpx.post(
                url,
                headers={"Authorization": f"Bearer {self.api_key}"},
                json={
                    "model": self.model,
                    "temperature": 0,
                    "messages": [
                        {"role": "system", "content": prompt},
                        {"role": "user", "content": str(packet)[:6000]},
                    ],
                },
                timeout=30.0,
            )
            resp.raise_for_status()
            import json

            body = resp.json()
            content = body["choices"][0]["message"]["content"]
            parsed = json.loads(content)
            if parsed.get("verdict") not in ("是", "否", "待核"):
                return None
            usage = body.get("usage") or {}
            self.last_usage = {
                "model": self.model,
                "input_tokens": usage.get("prompt_tokens"),
                "output_tokens": usage.get("completion_tokens"),
                "total_tokens": usage.get("total_tokens"),
            }
            parsed["_usage"] = self.last_usage
            return parsed
        except Exception:
            return None


def classify_list(
    *,
    title: str,
    url: str,
    text: str,
    edges: list[dict[str, Any]],
    failure_reasons: list[str] | None = None,
    model: ModelClient | None = None,
    use_model_on_ambiguous: bool = False,
    model_scope: str = "ambiguous",
) -> dict[str, Any]:
    """规则先行；难例可选调用 API 模型。返回判定、理由、信号、实体分组。"""
    signals = list_signals(edges, text)
    failures = failure_reasons or []
    if failures:
        return {
            "verdict": "待核",
            "reason": "；".join(failures),
            "signals": signals,
            "entity_group": "",
            "model_used": False,
        }
    if not text or len(text) < 80:
        return {
            "verdict": "待核",
            "reason": "正文过短或可能未加载",
            "signals": signals,
            "entity_group": "",
            "model_used": False,
        }

    content_edges = [e for e in edges if e["source_type"] in ("official_nav", "body") and len(e["anchor_text"]) >= 4]
    dated = [e for e in content_edges if any(c.isdigit() and "-" in c for c in (e["context"], e["anchor_text"]))]

    if signals["has_form_marker"] and signals["dated_anchor_count"] == 0:
        verdict, reason = "否", "咨询/预约/表单页面"
    elif signals["has_article_marker"] and signals["dated_anchor_count"] <= 1 and signals["pagination_count"] == 0:
        verdict, reason = "否", "单篇正文（标题、日期/来源与正文同页）"
    elif signals["dated_anchor_count"] >= 1 or (signals["pagination_count"] >= 1 and signals["titled_anchor_count"] >= 2):
        verdict, reason = "是", f"列表条目 {signals['dated_anchor_count']} 条带日期/分页 {signals['pagination_count']} 个"
    elif len(content_edges) >= 12 and signals["dated_anchor_count"] == 0:
        verdict, reason = "否", "多栏目导航聚合，未见统一发布列表"
    else:
        verdict, reason = "待核", "信号不足，需回查或人工确认"

    rule_verdict = verdict
    model_used = False
    should_call = (model_scope == "all") or (use_model_on_ambiguous and verdict == "待核")
    if should_call and model and model.enabled:
        packet = {
            "title": title,
            "url": url,
            "signals": signals,
            "sample_edges": [
                {"text": e["anchor_text"], "type": e["source_type"], "context": e["context"][:120]}
                for e in content_edges[:12]
            ],
            "text_head": text[:600],
        }
        result = model.classify(packet)
        if result:
            verdict = result["verdict"]
            reason += "；模型：" + result.get("reason", "")
            model_used = True

    return {
        "verdict": verdict,
        "reason": reason,
        "rule_verdict": rule_verdict,
        "signals": signals,
        "entity_group": title if verdict == "是" else "",
        "model_used": model_used,
        "usage": result.get("_usage") if model_used else None,
    }
