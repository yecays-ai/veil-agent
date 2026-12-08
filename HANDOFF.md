# HANDOFF

## 当前交接 · 第五阶段

- **G4 仓库长期治理施工中（第五阶段最后两单）**：PR1「确定性静态守卫、架构契约与健康基线脚本」已完成并提交 Ready PR，等待 Lan 合并确认；PR2「CI 分级接入、Windows 回归并行提速、依赖审计补扫与健康周报」按工单在 PR1 合入或确认后施工。守卫与周报只进 CI/本地脚本，不进桌面运行时，不改 Peter 运行行为。G1 收口（[#563](https://github.com/yecays-ai/veil-agent/pull/563)）已合入 main；部署与真实体验验收状态以 [STATUS.md](STATUS.md)、[ACCEPTANCE.md](docs/ACCEPTANCE.md) 为准。
- **剩余维护债务（明确未完成，不标为已清理）**：前端多样式表历史层叠与 `!important`、剩余宽泛异常/过度防御分支、高复杂度函数（如 `windows_interaction._invoke`、`executor_opencode.run`、`brain_health.run_health_scan`）及工单号测试归并，留待后续日常迭代按需处理；`tests/check_architecture_growth.py` 已在 CI 拦住新巨无霸与旧文件回潮。
- **当前进度与验收分工**：已合并状态以 [STATUS.md](STATUS.md) 为准，待验证行为以 [ACCEPTANCE.md](docs/ACCEPTANCE.md) 为准。合入主线不代表已部署或通过真机验收；已结案的离线研究及运行说明见[研究档案](https://github.com/yecays-ai/veil-agent/tree/399d8805d35d84128f95dbccc627654c92b916c8/research)。
- **底线提醒**：记忆专项已合入至 `#521`，设计与验收口径看[记忆专项总案](docs/phase4-memory-plan.md)；旧 P7 历史读取、管理和恢复不随退役运行路径裁掉；工具别名及其他现有产品能力按 Lan 决定保留。

## 历史交接

[历次施工停点和部署记录](https://github.com/yecays-ai/veil-agent/blob/883d378f0d643b76a69f1a6b9b6800e3aab215b2/HANDOFF.md)，只用于追溯。
