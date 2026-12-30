from __future__ import annotations

import hashlib
import json
import subprocess
import time
from pathlib import Path
from typing import Any

from .db import Database, jdump, new_id, now_iso
from .fetcher import extract_entries


VISIBLE_LINKS_JS = """() => Array.from(document.querySelectorAll('a[href]'))
  .filter(a => { const s=getComputedStyle(a); return s.display!=='none' && s.visibility!=='hidden'; })
  .map(a => ({t:(a.innerText||a.textContent||'').trim().slice(0,120), h:a.href}))
  .filter(x => x.h && !x.h.startsWith('javascript:'))"""

INTERACTIVE_JS = """() => Array.from(document.querySelectorAll('[role=tab], [aria-expanded], button, summary, a'))
  .filter(e => { const s=getComputedStyle(e); return s.display!=='none' && s.visibility!=='hidden'; })
  .map(e => ({tag:e.tagName, role:e.getAttribute('role')||'', expanded:e.getAttribute('aria-expanded')||'',
              text:(e.innerText||e.textContent||'').trim().slice(0,80), ref:e.getAttribute('data-ref')||''}))
  .filter(x => x.text && (x.role==='tab' || x.expanded==='false' || /更多|展开|菜单|导航|栏目|切换/.test(x.text)))
  .slice(0, 40)"""


class PlaywrightMCPClient:
    """以 stdio JSON-RPC 驱动 Playwright MCP；所有调用可被 ToolGateway/预算层包裹。"""

    def __init__(self, cli_path: str | Path, allowed_hosts: list[str]):
        self.cli_path = Path(cli_path)
        self.allowed_hosts = allowed_hosts
        self._id = 0
        self.proc = subprocess.Popen(
            ["node", str(self.cli_path), "--allowed-hosts", ",".join(allowed_hosts)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self.rpc(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "tree_demo", "version": "0.10"},
            },
        )

    def rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        assert self.proc.stdin and self.proc.stdout
        self._id += 1
        req_id = self._id
        self.proc.stdin.write(
            json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}}) + "\n"
        )
        self.proc.stdin.flush()
        while True:
            line = self.proc.stdout.readline()
            if not line:
                err = self.proc.stderr.read()[:500] if self.proc.stderr else ""
                raise RuntimeError(f"Playwright MCP exited: {err}")
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if msg.get("id") != req_id:
                continue
            if "error" in msg:
                raise RuntimeError(str(msg["error"])[:400])
            return msg.get("result", {})

    def call(self, tool: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.rpc("tools/call", {"name": tool, "arguments": args or {}})

    @staticmethod
    def content_text(result: dict[str, Any]) -> str:
        parts = []
        for c in result.get("content", []):
            if isinstance(c, dict) and c.get("type") == "text":
                parts.append(str(c.get("text", "")))
        return "\n".join(parts)

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
            self.proc.terminate()
            self.proc.wait(timeout=5)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass


def record_browser_action(
    db: Database,
    *,
    state: dict[str, Any],
    tool_name: str,
    target: dict[str, Any],
    result_text: str,
    page_state_id: str | None,
    duration_ms: int,
    arm: str,
    links: list[dict[str, str]] | None = None,
    before_hash: str | None = None,
    after_hash: str | None = None,
    screenshot_path: str | None = None,
    action_kind: str | None = None,
) -> str:
    """把一次浏览器动作与可见入口写入 browser_actions / entry_edges / evidence，保证 G₀ 可回放。"""
    action_id = new_id("br")
    digest = hashlib.sha256(result_text.encode("utf-8", "ignore")).hexdigest()[:16]
    db.insert(
        "browser_actions",
        {
            "action_id": action_id,
            "run_id": state["run_id"],
            "snapshot_id": state["snapshot_id"],
            "channel": "browser",
            "tool_name": tool_name,
            "target_json": jdump(target),
            "snapshot_hash": digest,
            "result_summary": result_text[:1000],
            "page_state_id": page_state_id,
            "duration_ms": duration_ms,
            "before_hash": before_hash,
            "after_hash": after_hash,
            "screenshot_path": screenshot_path,
            "action_kind": action_kind,
            "arm": arm,
            "created_at": now_iso(),
        },
    )
    if links and page_state_id:
        existing = {
            (r["resolved_url"], r["source_type"])
            for r in db.all(
                "SELECT DISTINCT resolved_url, source_type FROM entry_edges WHERE snapshot_id=?",
                (state["snapshot_id"],),
            )
        }
        edge_rows, ev_rows = [], []
        for i, lk in enumerate(links[:200], start=1):
            text, href = str(lk.get("t") or "").strip(), str(lk.get("h") or "").strip()
            if not href or href.startswith("javascript:") or (href, "interactive_nav") in existing:
                continue
            existing.add((href, "interactive_nav"))
            eid = new_id("ev")
            edge_rows.append(
                {
                    "edge_id": eid,
                    "snapshot_id": state["snapshot_id"],
                    "source_state_id": page_state_id,
                    "anchor_text": text[:200],
                    "href": href,
                    "resolved_url": href,
                    "context": text[:240],
                    "anchor_order": i,
                    "source_type": "interactive_nav",
                }
            )
            ev_rows.append(
                {
                    "evidence_id": eid,
                    "snapshot_id": state["snapshot_id"],
                    "kind": "browser_entry",
                    "from_state_id": page_state_id,
                    "to_url": href,
                    "snippet": text[:200],
                    "anchor_context": text[:240],
                    "breadcrumb": None,
                    "list_signal": None,
                    "source_group": page_state_id,
                    "created_at": now_iso(),
                }
            )
        db.many("entry_edges", edge_rows)
        db.many("evidence", ev_rows)
    return action_id
