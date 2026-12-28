from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from src.classifier import classify_list
from src.fetcher import FetchResult, extract_entries
from src.gateway import ApprovalRequired, BudgetGuard, ToolGateway, PolicyViolation
from src.runner import Runner

ROOT = Path(__file__).resolve().parent.parent


class FakeFetcher:
    def __init__(self):
        self.calls = []

    def fetch(self, url: str, allowed_hosts=None) -> FetchResult:
        self.calls.append(url)
        if "forbidden" in url:
            return FetchResult(ok=False, final_url=url, status=403, failure_reasons=["http_403"])
        if "list" in url:
            html = """
            <html><head><title>地方动态_国家林草局</title></head><body>
            <div class="position">首页 &gt; 资讯 &gt; 地方动态</div>
            <ul>
              <li><a href="/c/www/n1.jhtml">辽宁总林长令部署加强鸟类保护工作</a> 2026-12-18</li>
              <li><a href="/c/www/n2.jhtml">福建杉木高世代良种培育获重要进展</a> 2026-12-18</li>
              <li><a href="/c/www/n3.jhtml">内蒙古林草碳普惠交易服务平台上线运行</a> 2026-12-19</li>
            </ul>
            <a href="/c/www/list/index_2.jhtml">下一页</a>
            </body></html>
            """
        else:
            html = """
            <html><head><title>国家林业和草原局政府网</title></head><body>
            <nav>
              <a href="/c/www/list.jhtml">地方动态</a>
              <a href="/c/www/yaowen.jhtml">要闻</a>
            </nav>
            <a href="/c/www/forbidden.jhtml">受限测试页</a>
            </body></html>
            """
        return FetchResult(
            ok=True,
            final_url=url,
            status=200,
            html=html,
            title="地方动态_国家林草局" if "list" in url else "国家林业和草原局政府网",
            text_chars=len(html),
            module_count=2,
            anchor_count=len(extract_entries(html, url)[0]),
            html_hash=f"hash{len(html)}",
            failure_reasons=[],
        )


@pytest.fixture
def runner_factory(tmp_path):
    cfg = tmp_path / "config.yaml"
    shutil.copy(ROOT / "config.yaml", cfg)
    (tmp_path / "artifacts").mkdir(exist_ok=True)

    def make(*, auto_approve=True):
        return Runner(cfg, base_dir=tmp_path, fetcher=FakeFetcher(), auto_approve=auto_approve)

    return make


def test_init_and_config(runner_factory):
    r = runner_factory()
    assert r.config.source("forestry").home_url == "https://www.forestry.gov.cn/"
    assert r.db.path.exists()
    tables = {row["name"] for row in r.db.all("SELECT name FROM sqlite_master WHERE type='table'")}
    for name in ("runs", "snapshots", "page_states", "entry_edges", "evidence", "position_observations", "trees", "change_events", "approval_requests", "tool_calls", "budget_entries"):
        assert name in tables


def test_policy_and_budget(runner_factory):
    r = runner_factory()
    with pytest.raises(PolicyViolation):
        r.gateway.policy.check_host("https://example.com/a", ["www.forestry.gov.cn"])
    r.db.insert("runs", {
        "run_id": "run_test", "source_id": "forestry", "pipeline": "discovery", "arm": "baseline",
        "status": "created", "config_snapshot_json": "{}", "budget_limit_json": '{"per_run_requests": 1}',
        "budget_used_json": "{}", "created_at": "2026-12-28T00:00:00+00:00", "updated_at": "2026-12-28T00:00:00+00:00",
    })
    guard = BudgetGuard(r.db, "run_test", {"per_run_requests": 1})
    guard.reserve(requests=1)
    with pytest.raises(Exception, match="budget exceeded"):
        guard.reserve(requests=1)


def test_classifier_rules():
    list_html = "<ul><li><a href='/a'>辽宁总林长令部署加强鸟类保护工作</a> 2026-12-18</li><li><a href='/b'>福建杉木高世代良种培育获重要进展</a> 2026-12-18</li></ul><a href='/list_2'>下一页</a>"
    edges, _ = extract_entries(list_html, "https://www.forestry.gov.cn/c/www/list.jhtml")
    v = classify_list(title="地方动态", url="https://www.forestry.gov.cn/c/www/list.jhtml", text=list_html, edges=edges)
    assert v["verdict"] == "是"

    article_html = "<h1>中央农村工作会议在京召开</h1><p>发布日期：2026-12-18 来源：新华社</p><p>" + ("正文内容。" * 60) + "</p>"
    edges2, _ = extract_entries(article_html, "https://www.forestry.gov.cn/c/www/art.jhtml")
    v2 = classify_list(title="中央农村工作会议", url="https://www.forestry.gov.cn/c/www/art.jhtml", text=article_html, edges=edges2)
    assert v2["verdict"] == "否"

    v3 = classify_list(title="", url="", text="", edges=[], failure_reasons=["http_403"])
    assert v3["verdict"] == "待核"


def drive(r, first_out):
    out = first_out
    for _ in range(30):
        if out["status"] != "awaiting_review":
            return out
        intr = out["interrupt"][0].value
        kind = intr["type"]
        if kind == "approval_required":
            out = r.resume(out["run_id"], {"decision": "approve"})
        elif kind == "plan_review":
            out = r.resume(out["run_id"], {"action": "approve"})
        elif kind == "review_sheet":
            out = r.resume(out["run_id"], {"reviews": {}})
        else:
            raise AssertionError(f"unexpected interrupt: {kind}")
    raise AssertionError("too many interrupts")


def test_discovery_with_approval_and_review(runner_factory):
    r = runner_factory(auto_approve=False)
    out = r.start_run("forestry", "discovery", budget_override={"per_run_requests": 10})
    assert out["status"] == "awaiting_review"
    reqs = r.pending_approvals()
    assert len(reqs) == 1
    req = reqs[0]

    out = drive(r, out)
    assert out["status"] == "completed"
    assert r.db.one("SELECT * FROM runs WHERE run_id=?", (out["run_id"],))["status"] == "completed"
    assert r.db.all("SELECT * FROM position_observations")
    assert r.db.all("SELECT * FROM trees")
    assert r.db.all("SELECT * FROM tool_calls")
    assert r.db.one("SELECT * FROM approval_requests WHERE id=?", (req["id"],))["status"] == "approved"


def test_monitor_pipeline(runner_factory):
    r = runner_factory()
    first = drive(r, r.start_run("forestry", "discovery", budget_override={"per_run_requests": 10}))
    assert first["status"] == "completed"
    second = drive(r, r.start_run("forestry", "monitor", budget_override={"per_run_requests": 10}))
    assert r.db.one("SELECT * FROM runs WHERE run_id=?", (second["run_id"],))["status"] == "completed"
