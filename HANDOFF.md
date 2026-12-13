# HANDOFF

## 当前接手

- **从哪起步**：先看 [STATUS.md](STATUS.md) 的正式运行基线，再看 [ACCEPTANCE.md](docs/ACCEPTANCE.md) 的待验行为。主线、正式服务和真机体验分别记录。更新版本时，核对正式源码提交、服务重新启动和健康结果；只更新代码或 CI 通过，不记为正式已运行。
- **最近一次接力**：已读、个性化记忆及新记忆正文流程已进入正式运行基线。接下来随正常使用看 Peter 能否保留后来的理解、能否只更新有变化的记忆，以及 iPhone 和桌面上的前台已读表现。旧记忆没有在发布时被批量整理。
- **独立 UI 单**：[#612](https://github.com/yecays-ai/veil-agent/pull/612) 涉及一起的日子、收藏、聊天搜索、手机配色和语音倒数。小画框、手机首页重排和设置拆分均未纳入。
- **维护页**：发布和统计口径见 [维护说明](maintenance/README.md)；不从维护网页的更新时间推断 Peter 已更新。
- **日常维护再处理**：宽泛异常分支和过度防御、少数长函数（如 `windows_interaction._invoke`、`executor_opencode.run`、`brain_health.run_health_scan`），以及按工单号累积的测试。架构增长检查继续沿用，不另开 G1 专项。

## 历史交接

[上一版交接](https://github.com/yecays-ai/veil-agent/blob/34dd32cdc170209b5d611753cf93fc8a36a9af02/HANDOFF.md)保留此前移交与隔离验证记录。记忆设计见 [记忆专项总案](docs/phase4-memory-plan.md)，退役研究见[研究档案](https://github.com/yecays-ai/veil-agent/tree/399d8805d35d84128f95dbccc627654c92b916c8/research)。
