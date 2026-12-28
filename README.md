# tree_demo

单站栏目全量获取 + 覆盖诊断 + 自动修补建议 + 再次采集验证

本仓库是 `/Users/a0000/research/agent` 独立路线的实现仓库，当前为 **v0.3 代码骨架**，首信源为国家林草局（`https://www.forestry.gov.cn/`）。设计与数据模型见上级目录 `../docs/`。

## 已实现

- **配置与数据库**：`config.yaml` 冻结为 `config_snapshot`；SQLite WAL + 15 张表（sources、snapshots、page_states、entry_edges、evidence、column_positions、position_observations、trees、change_events、annotations、runs、run_events、tool_calls、approval_requests、model_calls、budget_entries）。
- **治理网关**：`ToolGateway`（read/write/external 分级、幂等键、执行缓存）、`ApprovalGate`（提案哈希绑定、`interrupt` 恢复不重复建单）、`BudgetGuard`（请求数/token/费用上限、超限先停）、`PolicyEngine`（域名与写路径白名单）。
- **两条 LangGraph 流水线**：
  - `discovery`：采集归档 → 入口/证据提取 → 发布列表判定（规则先行，难例可选 API 模型）→ 位置观测 → 草案树 → 计划复核中断 → 完成。
  - `monitor`：基线加载 → 父页复查 → 位置对齐 → 变更提案 → 复核单中断 → 完成。
- **接口与 CLI**：FastAPI + SSE 事件流、待审队列、`src.cli` 提供 `init-db / run / resume / status / events / approvals / serve`。
- **离线自测**：`tests/test_skeleton.py` 用 FakeFetcher 覆盖数据库、策略与预算、判定规则、审批/复核中断恢复、监控流水线；`5 passed`，不联网。

## 快速开始

```bash
cd /Users/a0000/research/agent/tree_demo
python3 -m pip install -r requirements.txt
python3 -m src.cli init-db
python3 -m pytest -q

# 单次连通性/解析检查（只抓 1 个页面，跳过写审批仅限本地测试）
python3 -m src.cli --auto-approve run --source forestry --pipeline discovery --budget-requests 1 --arm smoke
python3 -m src.cli status --run-id <run_id>
python3 -m src.cli resume --run-id <run_id> --decision '{"action":"approve"}'

# 启动本地 API
python3 -m src.cli serve
```

## 边界与未做

- 本骨架**不自动发起全站采集**；正式运行前需通过审批队列确认外部请求与写操作。
- 栏目树融合目前是草案版（按采纳观测生成树），方案 B 的冲突裁决与跨期位置编号匹配待下一步实现。
- 三个长期研究问题（图、反馈、模型）的独立贡献仍为**未检验**；对照臂定义见 `../docs/evaluation_design.md`。
