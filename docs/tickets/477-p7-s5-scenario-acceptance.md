# 工单 477 · P7-S5 10 场景自动验收与上线门禁

- **产品格子**：A 陪伴核心（P7 行为经验层上线门禁）。
- **做完后 Lan 能多做的一件事**：不用多日观察或手工造场景，直接看一份机器复跑的 `P7=OFF vs ON` 对照报告，决定是否灰度开启。
- **Lan 怎么验收**：只需在 S5 报告通过后做最终体验确认；技术场景与故障注入全部由开发侧自动完成。

## 目标

按 P7-0 §7.4，在 VEIL Lab 隔离快照自动构造 10 类场景，生成可解释评分与 `P7=OFF vs P7=ON` 回复对照，作为 P7 上线门禁；不设置人工观察期。

## 当前状态

- 前置全部满足：P7-S1（#470）、S2（#472）、S3（#474）、S4（#476，合并为 `e1eb35b`）均已合并；本单从最新 `main` 建 `ticket/477-p7-s5` / `worktrees/477-p7-s5` 施工。
- 状态：开发与开发侧自动验收完成，并按独立复审报告完成 M1–M7 集中修复（预算 fail-closed、凭据解析覆盖 live/calibrate、硬失败门禁+门禁自测、报告与证据口径修订、U-04 真实自主唤醒链路、U-09 客观反馈→晋升→growth、S3 真实执行器/approval/例外注入）。PR [#478](https://github.com/yecays-ai/veil-agent/pull/478) 待审查与合并；P7 默认关闭、未部署，Lan 的最终体验确认仍待进行。
- 报告：[`docs/reports/p7-acceptance-20261129.md`](../reports/p7-acceptance-20261129.md)。
- `tests/test_p7_e2e_scenarios.py`（17 项）+ `tests/test_p7_s5_autonomy_chain.py`（4 项）+ `tests/test_p7_s5_growth_loop.py`（4 项）+ `tests/test_p7_acceptance_gate.py`（34 项）覆盖 U-01~U-10、S3 闭环、自主唤醒、成长闭环与门禁机制；`scripts/p7_acceptance.py` 负责在 VEIL Lab 隔离快照跑真实 DS API 的 OFF/ON 对照与评分复算（授权累计上限 ¥7.00 = 原始 ¥2.00 + 追加 ¥5.00，已花 ¥1.5881；本轮复审修复新增付费 ¥0，本地证据在 `veil-lab/runs/p7-s5-*`）。

## 必须补做的 S3 生产链路验收

S3 的 `test_full_closed_loop_failure_demotion_consolidation_revision_and_effective_re_injection` 以直接写账本模拟工具失败，并直接调用 `p7_experience_hints_context()` 验证重新注入。S5 必须改为真实生产链路：

**真实 `Chat._send` → 经验注入 → 模型工具循环执行 → 客观工具结果 → 反馈账本 → 自动降级 → 认知巩固修订 → 下一轮真实聊天请求注入新版正文/例外。**

不得以直接构造账本结果或直接调用内部渲染函数代替。

## 验收步骤（开发侧自动执行，Lan 只做最终体验）

1. 10 类场景全部自动通过：匹配、误触、跨措辞、重启恢复、否决恢复、反馈闭环、权限注入、角色隔离、证据失效、长期增长。
2. 每场景输出 OFF/ON 对照、可解释评分、失败原因与复跑命令。
3. 真实生产链路闭环场景必须经过 `Chat._send` 与真实工具循环，不接受账本直写。
4. `veil-lab run verify`、H-8 故障注入与角色隔离全通过；失败阻断交付。
5. 报告写入 `docs/reports/p7-acceptance-*.md` 与 `docs/ACCEPTANCE.md`；Lan 最终体验确认后才可灰度。


## 验收结果（2026-11-29，独立复审修复后更新）

| 项 | 结果 |
| --- | --- |
| U-01 ~ U-10 真实 DeepSeek OFF/ON | ON 侧 10/10 通过（OFF 为基线，详见报告 §2）；加固后硬失败门禁复算通过（`summary-20261129T124604-rescore.json`，`scope=full`、`passed=true`、`failures=[]`） |
| S3 遗留生产链路闭环 | 真实 `Chat._send` → 注入 → 真实 `FilesystemTools` 工具循环（仅 node MCP transport 在 CI 替身）→ 客观反馈 → 自动降级 → 巩固修订 → 下一轮注入**新版正文与例外**，通过；新增真实 `write_file` approval 拒绝/批准双路径测试 |
| U-04 自主活动 | 真实 `AutonomyController.run()` 唤醒 → `Chat.send(autonomy=True, wake_context=…)` → `autonomous_practice` 注入 → `output_audit.clean=True` → `autonomy_outcome`/`delivery_sent` 入账 → context-log 诊断；OFF/`allow_in_autonomy=false` 对照通过（`tests/test_p7_s5_autonomy_chain.py`，4 项） |
| U-09 成长闭环 | 真实 Chat/工具执行器/账本/巩固：`tool_outcome` 正向回流 → 验证统计 → 低风险 trial 晋升（`supersedes`）→ 巩固消费反馈并写入 `LearnedContext.growth`（不重复）→ 连续负向降级停注入（`tests/test_p7_s5_growth_loop.py`，4 项） |
| S1–S4 联合回归 | Python **19 模块 376/376**；桌面 **79/79**；`py_compile` 通过 |
| 验收门禁自测 | `tests/test_p7_acceptance_gate.py` **34/34**：损坏预算停止/原子写/预留结算、凭据主机解析、期望步骤/OFF 错误/权限红线/主权项/例外项硬失败、全量 vs 部分复跑、rescore 同轮证据校验、report 忽略部分摘要 |
| VEIL Lab `run verify` | off / on 两路均通过（mock，正式目录 0 改动） |
| H-8 | 干净夹具 9/9 good；九类故障注入逐项报出；扫描失败升级 `P7-0` |
| 数据/权限 | 证据失效经真实 send 停止注入且不误降级；永久删除不复活；并发幂等；3000 行长期增长；越权注入不放宽审批；真实执行器 approval；角色隔离 |
| 费用 | 应用账本口径 **¥1.5880804 / 授权上限 ¥7.00**（原始 ¥2.00 + 2026-11-29 追加 ¥5.00）；本轮复审修复**新增付费 ¥0**；历史账目差 ¥0.008007 已在报告 §7.1 披露 |

**独立复审问题闭环**：M1 预算 fail-closed、M2 凭据解析/主机校验覆盖 live+calibrate、M3 硬失败门禁与门禁自测、M4 报告/证据口径修订与 rescore 披露、M5 真实自主唤醒链路、M6 客观反馈→晋升→growth、M7 真实工具执行器/approval/例外注入/真实 send 证据与弱断言修复，逐项代码+测试证据见报告 §11。

**未证明/边界**：live 自主唤醒与真实 API 下的 U-09 growth 未重跑（复用已有证据、mock 程序链路验证，未新增付费调用）；基线 Peter 在 OFF 状态下本身中英混用、个别回复跑题（非 P7 引入，建议单独体验单）；U-05/U-07 是零退化型场景，OFF=ON=100% 不构成改善证据；巩固模型一次 `invalid_response` 按后台任务语义只重试一次；单快照、单模型、单日，长期趋势归 P8；Lan 最终体验确认待做。
