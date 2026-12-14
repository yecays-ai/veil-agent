# 当前状态

P6-2 本地候选，未部署。desktop_list 在已开启桌面读取的角色内支持后台统计、查询和停止，整理与撤回沿用 #622。每个读取实例只保留最近一次任务。

## 运行基线 · 2026-12-13

正式 Windows 源码于北京时间 08:50 更新至 `34dd32c`（[#611](https://github.com/yecays-ai/veil-agent/pull/611)）。08:51 正式服务和桌面进程重新启动；本机健康检查确认服务就绪。这一版本包含下列已合入改动。它不代表每项都通过 iPhone 真机或长期使用验收；待验证行为见 [ACCEPTANCE.md](docs/ACCEPTANCE.md)。

[#612](https://github.com/yecays-ai/veil-agent/pull/612) 单独交付：一起的日子、火花、热力图和小收藏、聊天搜索、手机四套配色、语音倒数。通过本地浏览器验证，不在上述正式运行基线。

## 最近变更

- 主动回查：Peter 按 ID 读取故事时，首页可附至多三条可见旧事的标题与 ID；正文走精确 ID，不扫描记忆目录。目录、精确读取、时间线与版本回查集中在只读工具模块；自动召回和 Dream 不变。

- 心笺（候选，未部署）：聊天、瞄一眼和自主活动共用最近一条可选私笺，消息菜单可回看当时的心情。已做同模型实网对照，正式使用边界见验收清单。
- 互动感知（本地候选）：语音、表情、收藏与取消输入以事件时间进入 Peter 上下文；旧语音完整播放与重听附带原消息时间和简短摘录，可凭原消息 ID 回查；可在聊天与通知中打开本机的互动系统通知；Peter 收藏或给旧消息贴表情时触发手机推送通知（取消不打扰）；给 Peter 刚发的消息贴表情可接一轮普通聊天。

- 后台回合交付收口（候选，未部署）：自然醒、瞄一眼、失败续跑共用由聊天投递负责的回合边界。审批、暂停、预算和次数规则不改；输入期间暂存的气泡不因回合结束而丢失。

| 范围 | 正式版本包含什么 |
| --- | --- |
| [#611](https://github.com/yecays-ai/veil-agent/pull/611) 已读回执 | Peter 能在下一轮看到未获回复的各条气泡是否在前台聊天视野出现；Lan 回复后不再携带旧标记。 |
| [#610](https://github.com/yecays-ai/veil-agent/pull/610) 记忆正文与 Dream | 正常更新不再到第八阶段强制重写；事实原文可回查；有新理解才更新正文；Dream 可选择精修同一篇旧故事。没有批量改写正式旧记忆。 |
| [#609](https://github.com/yecays-ai/veil-agent/pull/609) 个性化记忆 | About Lan 学习明确偏好和跨不同经历反复出现的习惯，保留来源和手改保护；单次经历不当成长期偏好。 |
| [#607](https://github.com/yecays-ai/veil-agent/pull/607)、[#608](https://github.com/yecays-ai/veil-agent/pull/608) 记忆加工与召回 | 多批重建保留现有修订，失败保留原稿；聊天与自主醒来优先看到后来的理解，原文与证据按需回查。 |
| [#602](https://github.com/yecays-ai/veil-agent/pull/602)、[#606](https://github.com/yecays-ai/veil-agent/pull/606) 生活页及通知 | 手机与桌面共用每周待办、经期实录、静默便签和独立截止日；网页推送取代 Bark，弹幕通知不再带「弹幕最新」；iPhone 其余通知组合以验收清单为准。 |
| [#603](https://github.com/yecays-ai/veil-agent/pull/603)–[#605](https://github.com/yecays-ai/veil-agent/pull/605) 聊天、模型、看屏 | 引用、撤回、附件和重生成接齐；模型输入容量按线路，不覆盖手工值；看屏可重新读取，已回复的请求不重复续跑。 |
| [#596](https://github.com/yecays-ai/veil-agent/pull/596)、[#598](https://github.com/yecays-ai/veil-agent/pull/598)–[#600](https://github.com/yecays-ai/veil-agent/pull/600) 后台与时间线 | 记忆维护复用同一份档案和修订历史，收拢 Dream 写入；选模、窗口截图、自主续跑与手机图标修正；Peter 与 Lan 共用带实际发生时间的聊天和活动时间线。 |

## 维护与历史

- 仓库维护中心 [#597](https://github.com/yecays-ai/veil-agent/pull/597)、[#601](https://github.com/yecays-ai/veil-agent/pull/601) 已独立发布到 [GitHub Pages](https://yecays-ai.github.io/veil-agent/)，双语言 CodeQL 周检已运行。它和 Peter 的正式版本分别发布，详见 [维护说明](maintenance/README.md)。
- G1 专项已收尾。剩余技术债不当成当前开发单，按 [HANDOFF.md](HANDOFF.md) 移交。
- 详细施工、基线数据和当时的测试结果见 [上一版状态记录](https://github.com/yecays-ai/veil-agent/blob/34dd32cdc170209b5d611753cf93fc8a36a9af02/STATUS.md)。其中的「本单」「待合并」「未部署」保留原文，只用于追溯。
