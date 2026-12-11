# HANDOFF

## 当前交接 · 第五阶段

- **记忆卡理由与手机/电脑来源（本单，待合并）**：合入并部署后真机验收：旧经历卡详情能看到事件阶段保存的原始理由（Lan 手写的优先、流程标签不显示、无需迁移、不改旧记忆）；手机和电脑各真发一条，普通聊天模型输入与下一次自主醒来能区分「来自手机/来自电脑」，合批逐条保留，重启、最后一条撤回和无来源老记录都不丢来源也不乱猜。已删除的三份退役文档及索引行核对无现行引用。
- **G1 专项施工收尾**：本轮为最后一张 G1 收口 PR（补齐 `update-main.cmd` 更新前冷备份与核实后的代码/依赖/文案/状态文档清理）。合并后停止 G1 专项施工，不再追加零碎清理单；下一步由 Lan 批准并部署最新 `main`，按 [ACCEPTANCE.md](docs/ACCEPTANCE.md) 进入真实使用体验验收。
- **剩余维护债务（明确未完成，不标为已清理）**：剩余宽泛异常/过度防御分支、高复杂度函数（如 `windows_interaction._invoke`、`executor_opencode.run`、`brain_health.run_health_scan`）及工单号测试归并，留待后续日常迭代按需处理；`tests/check_architecture_growth.py` 已在 CI 拦住新巨无霸与旧文件回潮。
- **当前进度与验收分工**：已合并状态以 [STATUS.md](STATUS.md) 为准，待验证行为以 [ACCEPTANCE.md](docs/ACCEPTANCE.md) 为准。合入主线不代表已部署或通过真机验收；已结案的离线研究及运行说明见[研究档案](https://github.com/yecays-ai/veil-agent/tree/399d8805d35d84128f95dbccc627654c92b916c8/research)。
- **底线提醒**：记忆专项已合入至 `#521`，设计与验收口径看[记忆专项总案](docs/phase4-memory-plan.md)；旧 P7 历史读取、管理和恢复不随退役运行路径裁掉；工具别名及其他现有产品能力按 Lan 决定保留。

## 历史交接

[历次施工停点和部署记录](https://github.com/yecays-ai/veil-agent/blob/883d378f0d643b76a69f1a6b9b6800e3aab215b2/HANDOFF.md)，只用于追溯。
