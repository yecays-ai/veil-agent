# HANDOFF

## 当前交接 · 第五阶段

- **G1 专项施工收尾**：本轮为最后一张 G1 收口 PR（补齐 `update-main.cmd` 更新前冷备份与核实后的代码/依赖/文案/状态文档清理）。合并后停止 G1 专项施工，不再追加零碎清理单；下一步由 Lan 批准并部署最新 `main`，按 [ACCEPTANCE.md](docs/ACCEPTANCE.md) 进入真实使用体验验收。
- **G1 遗留 CSS 债收口单（[#588](https://github.com/yecays-ai/veil-agent/pull/588)，待合并、未部署）**：8 个桌面样式表按 `chat.html` 真实加载序逐声明核对层叠，删除 845 条被后续同选择器声明真实覆盖的声明与 151 个整条失效规则（生产 CSS −21756 字节、−109 行，`!important` 316→298），不新增文件、不合并样式表。聊天气泡外观归 `chat-theme.css`，玻璃层只留 `glass.css` 未被覆盖的贴纸胶囊与浮层，`#composer-footer` 的位置/间距归 `desktop-visual-system.css`、颜色与上边框归 `chat-theme.css`；`workspace-shell.css` 强覆盖保留。改前/改后 10 种状态比对计算样式、布局与整页像素均 0 差异；桌面 97 项 node 契约测试与 47 项相关 Python 测试通过，Electron 真窗口与真机未验，留待部署后确认。
- **剩余维护债务（明确未完成，不标为已清理）**：剩余宽泛异常/过度防御分支、高复杂度函数（如 `windows_interaction._invoke`、`executor_opencode.run`、`brain_health.run_health_scan`）及工单号测试归并，留待后续日常迭代按需处理；`tests/check_architecture_growth.py` 已在 CI 拦住新巨无霸与旧文件回潮。
- **当前进度与验收分工**：已合并状态以 [STATUS.md](STATUS.md) 为准，待验证行为以 [ACCEPTANCE.md](docs/ACCEPTANCE.md) 为准。合入主线不代表已部署或通过真机验收；已结案的离线研究及运行说明见[研究档案](https://github.com/yecays-ai/veil-agent/tree/399d8805d35d84128f95dbccc627654c92b916c8/research)。
- **底线提醒**：记忆专项已合入至 `#521`，设计与验收口径看[记忆专项总案](docs/phase4-memory-plan.md)；旧 P7 历史读取、管理和恢复不随退役运行路径裁掉；工具别名及其他现有产品能力按 Lan 决定保留。

## 历史交接

[历次施工停点和部署记录](https://github.com/yecays-ai/veil-agent/blob/883d378f0d643b76a69f1a6b9b6800e3aab215b2/HANDOFF.md)，只用于追溯。
