# HANDOFF

## 当前交接 · 第五阶段

- B4 已随 [#549](https://github.com/yecays-ai/veil-agent/pull/549) 合入主线；Ghost 离线验证已通过。合入不代表部署或真机验收；待验证项见 [ACCEPTANCE](docs/ACCEPTANCE.md)。

- B3：按 [待验收清单](docs/ACCEPTANCE.md) 核对两条闭环；进度与部署见 [STATUS](STATUS.md)。
- A3 见 [#543](https://github.com/yecays-ai/veil-agent/pull/543)。B2 [#544](https://github.com/yecays-ai/veil-agent/pull/544) 已合入 main、未部署；B1 [#545](https://github.com/yecays-ai/veil-agent/pull/545) 已合并；Lan 开始真机验收。续修 [#547](https://github.com/yecays-ai/veil-agent/pull/547)：通知、审批、弹幕与打印回执连续性；最后一次醒来可申请加一次。体验项见 ACCEPTANCE，未部署。
- 当前进度以 [STATUS.md](STATUS.md) 为准；[ACCEPTANCE.md](docs/ACCEPTANCE.md) 单独记录体验验收。合入主线不代表已部署或通过真机验收。
- [#536](https://github.com/yecays-ai/veil-agent/pull/536) 已合入，未部署。G3 后续暂停；已结案的离线研究及运行说明见[研究档案](https://github.com/yecays-ai/veil-agent/tree/399d8805d35d84128f95dbccc627654c92b916c8/research)。
- [#539](https://github.com/yecays-ai/veil-agent/pull/539) 打印跟进：原功能修复的 9 个审查线程已结案；剩余两条 opengrep 告警来自同一子进程调用。固定脚本通过 `-EncodedCommand` 运行，模型数据仅走 JSON stdin，OS 继承的 `SystemRoot` 不接受工具参数覆盖；新增离线测试验证命令不随恶意内容改变、预览提交原件一致和同一 proof 不重打。只标记该调用点的两条误报，未改打印行为、权限或全局安全规则。54 项定向离线回归通过；最终 CI／复审结果见 PR。不合并、不部署、不真实出纸。
- 记忆专项已合入至 #521。不重跑 M1–M5 的旧工单。设计与验收口径看[记忆专项总案](docs/phase4-memory-plan.md)；旧 P7 历史读取、管理和恢复不随退役运行路径裁掉。

## 历史交接

[历次施工停点和部署记录](https://github.com/yecays-ai/veil-agent/blob/883d378f0d643b76a69f1a6b9b6800e3aab215b2/HANDOFF.md)，只用于追溯。
