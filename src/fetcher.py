from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from .config import Config
from .gateway import PolicyEngine

DATE_RE = re.compile(r"20\d{2}[-/.年]\d{1,2}(?:[-/.月]\d{1,2})?")
PAGINATION_TEXT = {"首页", "上一页", "下一页", "末页", "最后一页", "上页", "下页"}


@dataclass
class FetchResult:
    ok: bool
    final_url: str
    status: int | None = None
    html: str = ""
    title: str = ""
    text_chars: int = 0
    module_count: int = 0
    anchor_count: int = 0
    html_hash: str = ""
    failure_reasons: list[str] = field(default_factory=list)


class Fetcher:
    def __init__(self, config: Config, client: httpx.Client | None = None):
        self.config = config
        self.policy = PolicyEngine(config)
        self._client = client or httpx.Client(
            follow_redirects=True,
            timeout=20.0,
            headers={"User-Agent": "tree_demo/0.3 (+local research)"},
        )

    def close(self) -> None:
        self._client.close()

    def fetch(self, url: str, allowed_hosts: list[str] | None = None) -> FetchResult:
        try:
            self.policy.check_host(url, allowed_hosts)
        except Exception as exc:
            return FetchResult(ok=False, final_url=url, failure_reasons=[f"policy:{exc}"])
        try:
            resp = self._client.get(url)
        except Exception as exc:
            return FetchResult(ok=False, final_url=url, failure_reasons=[f"request_error:{type(exc).__name__}"])
        final_url = str(resp.url)
        reasons: list[str] = []
        if resp.status_code != 200:
            reasons.append(f"http_{resp.status_code}")
        html = resp.text
        try:
            soup = BeautifulSoup(html, "lxml")
        except Exception:
            soup = BeautifulSoup(html, "html.parser")
        title = (soup.title.get_text(strip=True) if soup.title else "") or ""
        if not title:
            reasons.append("no_title_html")
        for tag in soup(["script", "style", "noscript"]):
            tag.decompose()
        text = soup.get_text(" ", strip=True)
        anchors = soup.find_all("a")
        return FetchResult(
            ok=not reasons,
            final_url=final_url,
            status=resp.status_code,
            html=html,
            title=title,
            text_chars=len(text),
            module_count=len(soup.find_all(["section", "article", "div"], class_=True)),
            anchor_count=len(anchors),
            html_hash=hashlib.sha256(html.encode("utf-8", "ignore")).hexdigest()[:16],
            failure_reasons=reasons,
        )


def detect_breadcrumb(soup: BeautifulSoup) -> str:
    for selector in (".breadcrumb", ".crumbs", ".position", ".location", "[class*='bread']", "[id*='position']", "[class*='current']"):
        node = soup.select_one(selector)
        if node:
            txt = node.get_text(" ", strip=True)
            if 2 <= len(txt) <= 200:
                return txt
    return ""


def extract_entries(html: str, base_url: str) -> tuple[list[dict[str, Any]], str]:
    """返回 (entry_edges, breadcrumb)。"""
    try:
        soup = BeautifulSoup(html, "lxml")
    except Exception:
        soup = BeautifulSoup(html, "html.parser")
    breadcrumb = detect_breadcrumb(soup)
    edges: list[dict[str, Any]] = []
    for order, a in enumerate(soup.find_all("a"), start=1):
        href = a.get("href")
        if not href or str(href).strip().lower().startswith(("javascript:", "#", "mailto:", "tel:")):
            continue
        text = a.get_text(" ", strip=True)
        resolved = urljoin(base_url, str(href).strip())
        if urlparse(resolved).scheme not in ("http", "https"):
            continue
        parent = a.parent
        context = parent.get_text(" ", strip=True)[:240] if parent else text
        classes = " ".join(
            [str(c) for c in (parent.get("class") or [])] + [str(c) for c in (a.get("class") or [])]
        ).lower()
        parent_chain = " ".join(p.name or "" for p in list(a.parents)[:4]).lower()
        if "bread" in classes or "crumb" in classes or "position" in classes:
            source_type = "breadcrumb"
        elif text in PAGINATION_TEXT or re.fullmatch(r"\d+", text.strip()):
            source_type = "pagination"
        elif any(k in parent_chain for k in ("nav", "menu", "header")):
            source_type = "official_nav"
        else:
            source_type = "body"
        edges.append(
            {
                "anchor_text": text[:200],
                "href": str(href).strip(),
                "resolved_url": resolved,
                "context": context,
                "anchor_order": order,
                "source_type": source_type,
            }
        )
    return edges, breadcrumb


def list_signals(edges: list[dict[str, Any]], text: str) -> dict[str, Any]:
    dated = [e for e in edges if DATE_RE.search(e["context"]) or DATE_RE.search(e["anchor_text"])]
    titled = [e for e in edges if len(e["anchor_text"]) >= 8 and e["source_type"] in ("official_nav", "body")]
    pagination = [e for e in edges if e["source_type"] == "pagination"]
    return {
        "dated_anchor_count": len(dated),
        "titled_anchor_count": len(titled),
        "pagination_count": len(pagination),
        "has_list_marker": bool(DATE_RE.search(text) and len(titled) >= 2),
        "has_article_marker": any(k in text for k in ("发布日期：", "来源：", "发布时间：")),
        "has_form_marker": any(k in text for k in ("立即提交", "验证码", "我要咨询", "预约登记")),
    }
