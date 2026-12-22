# 当前状态

## 正式运行

- **2026-12-22（北京时间）**：Windows 正式源码、桌面包均已更新至 `e4399bd1`（[#682](https://github.com/yecays-ai/veil-agent/pull/682)），一并带上 [#680](https://github.com/yecays-ai/veil-agent/pull/680) 与 [#681](https://github.com/yecays-ai/veil-agent/pull/681)。更新前的正式基线是 `ae0e2a73`（[#679](https://github.com/yecays-ai/veil-agent/pull/679)），不是 #647。
- **部署核验已通过**：备份校验 4,306 个文件；新桌面窗口有响应，新后端报告就绪；手机 HTTPS 返回新版聊天资源，内容与本机新版一致。已核对两处本地打印热修仍保留；部署核验不等于 iPhone 真机或正式记忆长期表现签收；打印另有 Lan 的实际收纸确认。
- **本次上线内容**：#680 收敛聊天输入、投递与 Hub；#681 统一记忆写入并优化召回；#682 将 Dream 的输入失败与无材料、主动停止分开，补足 Windows 应用扫描与日程通知的诊断，并消除最后一个后端导入环。功能验收结果及未完成项统一见 [验收清单](docs/ACCEPTANCE.md)。

## 当前进度

- #655、#656、#665、#668 等旧条目对应的合并内容已包含在上述正式主线，不再列作未部署候选；具体行为是否签收，以验收清单的证据为准。
- **Lan 已签收实际打印与 QQ 基本功能**：已收到实体打印；正式 QQ 小号的私聊同步、向朋友发消息、发布说说均已验收。实时动态评论、特殊协议能力与故障恢复不在这次基本功能签收证据内。
- P6 宿主/后台与 P7 收敛已完成多项隔离验收。#651 自主链路用真实 Windows、调度和本机 HTTP、隔离角色与脚本化模型走通四次唤醒及 22 个工具调用；另走通 Lab 创作交付。未用真正的付费模型、未操作正式联系人或实体设备，不把它记成正式全体验验收。
- 后续只追实际待验：iPhone 当前版本真机链路、正式记忆表现和未闭环的真实第三方场景。正式记忆复检安排在 12 月 29 日，不批量改写正式数据。
- 原生能力替换（PR #684，未合并、未部署）：基于 `origin/main`（`e4399bd1`，施工起点 `d44f991d`）。Chrome 改用官方 Playwright MCP Extension 0.0.88（25 个 `browser_*` 工具，复用现有 stdio MCP 生命周期）；在临时 Chromium/Chrome profile 实测已登录页读取、查找、展开、切已有标签、截图（ImageContent 回传）、搜索与重连；token+resume 自动恢复标签组按官方文档接入，尚未在临时 profile 独立走通；未在 Lan 正式 Chrome 上装扩展/Allow。GitHub 改用官方 `github-mcp-server` v1.14.0 本地 stdio（官方全目录，隔离发现 91 个：57 个已知只读直跑，写入或未知操作执行前审批）；在一次性私有测试仓完成读、Issue/评论、分支/文件/PR、Actions 触发与读回清理，未走真实审批通过分支/正式仓库写入。Lab Docker Python 退役，宿主 `run_command` 承接脚本/产物/退出码/后台/Stop；Lab 预览与小游戏保留。小红书因真实 Chrome 已登录态未能在本机验证，按工单保留旧侧车与专用实现，不写双轨。审批按动作后果：浏览器读页面/查找/明确展开/切标签/截图直跑，填内容、提交、发送、上传、脚本执行等先审批；GitHub 未知工具默认审批，外部 `readOnlyHint` 不作依据。删除 `browser_tools`、Guest/public-web 启动、`github_readonly`、`lab_python` 及失效测试/配置/别名。未调用付费模型、未碰正式 Peter/正式数据；真机与体验验收见 `docs/ACCEPTANCE.md`。

## 历史

- [2026-12-22 清理前状态及旧施工记录](https://github.com/yecays-ai/veil-agent/blob/e4399bd1cf455580291683d7b7da4450e1c5834c/STATUS.md) 保留原始统计、测试口径与当时的候选快照；旧条目的「未部署」不表示今天的状态。
- [2026-12-13 历史状态](https://github.com/yecays-ai/veil-agent/blob/34dd32cdc170209b5d611753cf93fc8a36a9af02/STATUS.md) 保留更早的基线。维护站独立发布，不能凭更新时间推断 Peter 版本。
