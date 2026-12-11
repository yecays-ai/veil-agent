# HANDOFF

## 当前交接 · 第五阶段

- **仓库维护中心 #597**：进度见 [STATUS.md](STATUS.md)，发布和数据口径见 [维护说明](maintenance/README.md)，评审见 [PR #597](https://github.com/yecays-ai/veil-agent/pull/597)。
- **G1 专项施工收尾**：本轮为最后一张 G1 收口 PR（补齐 `update-main.cmd` 更新前冷备份与核实后的代码/依赖/文案/状态文档清理）。合并后停止 G1 专项施工，不再追加零碎清理单；下一步由 Lan 批准并部署最新 `main`，按 [ACCEPTANCE.md](docs/ACCEPTANCE.md) 进入真实使用体验验收。
- **剩余维护债务（明确未完成，不标为已清理）**：剩余宽泛异常/过度防御分支、高复杂度函数（如 `windows_interaction._invoke`、`executor_opencode.run`、`brain_health.run_health_scan`）及工单号测试归并，留待后续日常迭代按需处理；`tests/check_architecture_growth.py` 已在 CI 拦住新巨无霸与旧文件回潮。
- **时间线连贯性（本单，待合并、未部署）**：请求副本的每条历史记录带绝对本地分钟，15 分钟分隔线与桌面一致；系统通知/审批回执带落盘时间进同一条线；自主消息 p.s. 每次醒来只写一份并补「她自 X 后没写、期间醒来 N 次」，来自完整会话日志；`time_ledger` 不再每轮重算 gap。正式 `data/peter` 未改。Peter 视角真实模型隔离验收已用 deepseek 在 veil-lab 跑完 5 场景（实花 ¥0.2318，授权上限 ¥3）：设置通知事件块带分隔线与落盘时间、回来时不重播旧晚安、三次没回他知道、窗口裁到 4 轮 p.s. 仍准确。下一步：CI 全绿 + 独立审查后由 Lan 决定合并与部署。
- **当前进度与验收分工**：已合并状态以 [STATUS.md](STATUS.md) 为准，待验证行为以 [ACCEPTANCE.md](docs/ACCEPTANCE.md) 为准。合入主线不代表已部署或通过真机验收；已结案的离线研究及运行说明见[研究档案](https://github.com/yecays-ai/veil-agent/tree/399d8805d35d84128f95dbccc627654c92b916c8/research)。
- **底线提醒**：记忆专项已合入至 `#521`，设计与验收口径看[记忆专项总案](docs/phase4-memory-plan.md)；旧 P7 历史读取、管理和恢复不随退役运行路径裁掉；工具别名及其他现有产品能力按 Lan 决定保留。

## 历史交接

[历次施工停点和部署记录](https://github.com/yecays-ai/veil-agent/blob/883d378f0d643b76a69f1a6b9b6800e3aab215b2/HANDOFF.md)，只用于追溯。
