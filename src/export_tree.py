from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from typing import Any

import openpyxl

TYPE_CODE = {"栏目": 1, "内容页": 2, "栏目跳转入口": 3}


def load_delivery_rows(xlsx: Path) -> tuple[str, str, list[dict[str, Any]]]:
    wb = openpyxl.load_workbook(xlsx, read_only=True, data_only=True)
    ws = wb["column_tree_result"]
    it = ws.iter_rows(values_only=True)
    hdr = next(it)
    rows = [dict(zip(hdr, r)) for r in it if any(x is not None for x in r)]
    first = rows[0] if rows else {}
    return str(first.get("信源编码") or ""), str(first.get("信源名称") or ""), rows


def build_tree(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按完整路径建树，输出与前端原型 REAL_TREES 一致的紧凑节点 {n,t,c}。"""
    roots: list[dict[str, Any]] = []
    index: dict[tuple[str, ...], dict[str, Any]] = {}
    for r in rows:
        full = str(r.get("完整路径") or "")
        parts = [p for p in full.split("/") if p]
        if not parts:
            name = str(r.get("栏目名称") or "").strip()
            if not name:
                continue
            parts = [name]
        node = index.get(tuple(parts))
        if node is None:
            node = {"n": parts[-1], "t": TYPE_CODE.get(str(r.get("页面类型") or ""), 1), "c": []}
            index[tuple(parts)] = node
            parents = tuple(parts[:-1])
            if parents:
                parent = index.get(parents)
                if parent is None:
                    parent = {"n": parents[-1], "t": 1, "c": []}
                    index[parents] = parent
                    if len(parents) > 1:
                        p2 = index.get(parents[:-1])
                        if p2 is None:
                            p2 = {"n": parents[-2], "t": 1, "c": []}
                            index[parents[:-1]] = p2
                            # 极端深度兜底：挂到最近已存在祖先
                            for k in range(len(parents) - 2, 0, -1):
                                anc = index.get(parents[:k])
                                if anc is not None:
                                    anc["c"].append(p2)
                                    break
                            else:
                                roots.append(p2)
                        p2["c"].append(parent)
                    else:
                        roots.append(parent)
                parent["c"].append(node)
            else:
                roots.append(node)
        else:
            # 同一路径多行时保留非内容页类型优先级（栏目 > 栏目跳转入口 > 内容页）
            t = TYPE_CODE.get(str(r.get("页面类型") or ""), 1)
            if t < node["t"]:
                node["t"] = t
        # 附带机器可读元数据，前端忽略未知字段
        node["url"] = r.get("来源网址") or r.get("网址") or ""
        node["full_path"] = full
    return roots


def export_tree(xlsx: Path, out_dir: Path) -> dict[str, Path]:
    site_id, site_name, rows = load_delivery_rows(xlsx)
    tree = build_tree(rows)
    out_dir.mkdir(parents=True, exist_ok=True)

    compact = out_dir / "tree_compact.json"
    compact.write_text(json.dumps({site_id: tree}, ensure_ascii=False), encoding="utf-8")

    full = out_dir / "tree_full.json"
    full.write_text(
        json.dumps(
            {
                "SITES": [
                    {
                        "id": site_id,
                        "code": site_id,
                        "name": site_name,
                        "url": "http://www.forestry.gov.cn/",
                        "grade": "S",
                        "status": "正常",
                        "cols": len(rows),
                        "tree": tree,
                    }
                ],
                "rows": len(rows),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    html = out_dir / "tree_preview.html"
    html.write_text(PREVIEW_HTML.replace("__TREE_JSON__", json.dumps({site_id: tree}, ensure_ascii=False)), encoding="utf-8")
    return {"compact": compact, "full": full, "preview": html}


PREVIEW_HTML = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>栏目树预览 · 国家林草局</title>
<style>
:root{--blue:#1a56a0;--line:#dbe3ee;--txt:#25344b;--sub:#6b7a90;--bg:#f2f5f9;--card:#fff}
*{box-sizing:margin-box} body{margin:0;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",sans-serif;background:var(--bg);color:var(--txt)}
.wrap{display:flex;gap:14px;padding:16px;height:calc(100vh - 32px)}
.left{width:280px;background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px;overflow:auto}
.left input{width:100%;height:32px;border:1px solid var(--line);border-radius:7px;padding:0 10px;font-size:12.5px;margin-bottom:10px}
.site{padding:8px 10px;border-radius:7px;cursor:pointer;font-weight:600;font-size:13px}
.site.on{background:#eaf2fb;color:var(--blue)}
.right{flex:1;background:var(--card);border:1px solid var(--line);border-radius:10px;overflow:auto;padding:12px 16px}
.bar{display:flex;align-items:center;gap:12px;margin-bottom:12px;font-size:12.5px;color:var(--sub)}
.bar input[type=range]{width:140px}
ul{list-style:none;padding-left:18px;border-left:1px dashed var(--line);margin:4px 0}
ul.root{padding-left:0;border-left:0}
li{margin:3px 0;font-size:13px}
.row{display:flex;align-items:center;gap:8px;padding:4px 6px;border-radius:6px}
.row:hover{background:#f4f8fd}
.caret{cursor:pointer;width:14px;color:var(--sub);display:inline-block}
.dot{width:7px;height:7px;border-radius:50%;background:var(--blue);flex:none}
.t1 .dot{background:#5ab8e8}.t2 .dot{background:#a98bef}.t3 .dot{background:#eeb63e}
.tag{font-size:11px;color:var(--sub);border:1px solid var(--line);border-radius:4px;padding:0 5px}
a{color:var(--blue);text-decoration:none;font-size:11.5px}
</style></head><body>
<div class="wrap"><div class="left"><input id="q" placeholder="搜索信源 / 栏目…">
<div id="sites"></div></div><div class="right">
<div class="bar"><b id="title">栏目树</b><span id="cnt"></span>
<label>展开层级 <input type="range" id="depth" min="1" max="8" value="3"><span id="dv">3</span></label></div>
<div id="canvas"></div></div></div>
<script>
const DATA=__TREE_JSON__;
const TPT={1:"栏目",2:"内容页",3:"栏目跳转入口"};
let state={site:Object.keys(DATA)[0],depth:3,kw:""};
function count(n){return 1+(n.c||[]).reduce((a,x)=>a+count(x),0)}
function esc(s){return String(s||"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]))}
function renderSites(){const q=state.kw.toLowerCase();document.getElementById("sites").innerHTML=Object.entries(DATA).map(([id,tree])=>{
const c=tree.reduce((a,n)=>a+count(n),0);return `<div class="site ${id===state.site?"on":""}" onclick="state.site='${id}';renderSites();renderTree()">国家林业和草原局 <span class="tag">${c} 节点</span></div>`}).join("")}
function nodeHtml(n,d,depth,path){const kids=n.c||[];const hit=!state.kw||esc(n.n).toLowerCase().includes(state.kw)||kids.some(k=>nodeMatch(k,state.kw));if(!hit)return "";
const open=d<depth||state.kw;return `<li class="t${n.t||1}"><div class="row"><span class="caret" onclick="this.parentElement.nextElementSibling&&(this.parentElement.nextElementSibling.style.display=this.parentElement.nextElementSibling.style.display==='none'?'':'none')">${kids.length?(open?'▼':'▶'):''}</span><span class="dot"></span><span>${esc(n.n)}</span><span class="tag">${TPT[n.t]||""}</span>${n.url?`<a href="${esc(n.url)}" target="_blank">链接</a>`:""}</div>${kids.length?`<ul style="display:${open?'':'none'}">${kids.map(k=>nodeHtml(k,d+1,depth,path.concat(n.n))).join("")}</ul>`:""}</li>`}
function nodeMatch(n,q){return esc(n.n).toLowerCase().includes(q)||(n.c||[]).some(k=>nodeMatch(k,q))}
function renderTree(){const tree=DATA[state.site]||[];const c=tree.reduce((a,n)=>a+count(n),0);document.getElementById("title").textContent="国家林业和草原局 · 栏目树";document.getElementById("cnt").textContent=`${c} 个节点（与企业交付表一致）`;document.getElementById("canvas").innerHTML=`<ul class="root">${tree.map(n=>nodeHtml(n,1,state.depth,[])).join("")}</ul>`}
document.getElementById("q").addEventListener("input",e=>{state.kw=e.target.value.trim().toLowerCase();renderSites();renderTree()});
document.getElementById("depth").addEventListener("input",e=>{state.depth=+e.target.value;document.getElementById("dv").textContent=e.target.value;renderTree()});
renderSites();renderTree();
</script></body></html>"""
