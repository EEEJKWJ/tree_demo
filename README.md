# tree_demo

单站栏目全量获取 + 覆盖诊断 + 自动修补建议 + 再次采集验证

本仓库是 `/Users/a0000/research/agent` 独立路线的实现仓库，当前为 **v0.5**，首信源为国家林草局（`https://www.forestry.gov.cn/`）。设计与数据模型见上级目录 `../docs/`。

## 已实现

- **配置与数据库**：`config.yaml` 冻结为 `config_snapshot`；SQLite WAL + 15 张表（sources、snapshots、page_states、entry_edges、evidence、column_positions、position_observations、trees、change_events、annotations、runs、run_events、tool_calls、approval_requests、model_calls、budget_entries）。
- **治理网关**：`ToolGateway`（read/write/external 分级、幂等键、执行缓存）、`ApprovalGate`（提案哈希绑定、`interrupt` 恢复不重复建单）、`BudgetGuard`（请求数/token/费用上限、超限先停）、`PolicyEngine`（域名与写路径白名单）。
- **方案 B 证据融合（`src/fusion.py`）**：按场景、来源组、冲突与结构约束裁决父级；唯一决定性证据（位置栏 + 正式导航）采纳，冲突项进 `review_items` 待人工，同址多路径只建疑似同源 `column_entities` 关联、不自动合并位置。
- **跨期位置匹配（`src/matching.py`）**：按位置编号、入口证据、页面指纹与面包屑对齐；分类新增路径、入口撤下但可采集、删除/下线候选、父级迁移/链路变更、目标网址变更/换链、采集缺抓与推断修订，区分网站真变化与算法/采集原因。
- **M2 疑点定向复查（`src/recheck.py`）**：按「父页 → 相邻栏目 → 目标列表」去重复查疑似变更，受预算与审批约束，复查证据回写 `change_events`，用于区分入口撤下、栏目下线、父级迁移与采集缺抓。
- **D1 图查询（`src/graph_query.py`）**：G₀ 查询视图（`entry_sources_for`、`paths_to`、`conflicts_for`、`coverage_gaps`、`siblings_of`），并与 D0 平铺表查询做同证据结果一致性与扫描代价对比；缺口与冲突进入 `plan_review` 复核包。
- **三问对照臂基础设施（`src/evaluation.py`）**：`eval-arm` 按臂同预算运行，`eval-report` 输出配对事实汇总；对照臂矩阵与实现状态公开，不把额外预算算给机制。
- **两条 LangGraph 流水线**：
  - `discovery`：采集归档 → 入口/证据提取 → 发布列表判定（规则先行，难例可选 API 模型）→ 位置观测 → 方案 B 融合建树 → 计划复核中断 → 完成。
  - `monitor`：基线加载 → 父页复查 → 跨期匹配与变更分类 → 复核单中断 → 完成。
- **接口与 CLI**：FastAPI + SSE 事件流、待审队列、`src.cli` 提供 `init-db / run / resume / status / events / approvals / serve`。
- **离线自测**：`tests/test_skeleton.py` 用 FakeFetcher 覆盖数据库、策略与预算、判定规则、审批/复核中断恢复、监控流水线；`5 passed`，不联网。

## 快速开始

```bash
cd /Users/a0000/research/agent/tree_demo
python3 -m pip install -r requirements.txt
python3 -m src.cli init-db
python3 -m pytest -q   # 11 passed（含方案 B 融合、跨期匹配、M2 复查、D1 图查询与对照臂离线测试）

# D1 图查询与 D0 平铺表同证据对比
python3 -m src.cli graph-query --snapshot <snapshot_id> --url "https://www.forestry.gov.cn/c/www/jcxx.jhtml" --compare

# 对照臂事实汇总（不构成效果结论）
python3 -m src.cli eval-arm --arm D3a --source forestry --pipeline discovery --budget-requests 3
python3 -m src.cli eval-report --base D3a --test D3b

# 单次连通性/解析检查（只抓 1 个页面，跳过写审批仅限本地测试）
python3 -m src.cli --auto-approve run --source forestry --pipeline discovery --budget-requests 1 --arm smoke
python3 -m src.cli status --run-id <run_id>
python3 -m src.cli resume --run-id <run_id> --decision '{"action":"approve"}'

# 启动本地 API
python3 -m src.cli serve
```

## 边界与未做

- 本骨架**不自动发起全站采集**；正式运行前需通过审批队列确认外部请求与写操作。
- 方案 B 冲突裁决与跨期位置匹配已实现骨架；真实对照评测尚未执行，缺多期同站观测与已核实变化/未变样例。
- 三个长期研究问题（图、反馈、模型）的独立贡献仍为**未检验**；对照臂定义见 `../docs/evaluation_design.md`。
