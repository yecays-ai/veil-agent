# 工单 478 · A-05 经历整理失败恢复与 H-8/H-9 巡检口径修复

- **产品格子**：A 陪伴核心（记忆连续与经历整理可靠性）。
- **做完后 Lan 能多做的一件事**：在隔离预览的健康页看到“这次经历整理有哪些草稿没写进去、现在在等什么、哪些已经恢复/已覆盖”，不再需要开发 Agent 翻日志；恢复后的内容不会重复写。
- **Lan 怎么验收**：按本工单末尾 3 步在隔离预览操作；不需要跑测试或手工造故障。

## 目标

撤销 A-05 基于 `output` 字段的错误结案，保全历史失败草稿并接通既有恢复能力；修复逐字门误伤事实、格式失败无重试、checkpoint 前进后草稿失联；修正 H-8/H-9 把环形日志当窗口、把已结案历史当当前告警、漏读 `degraded` 的口径。不新增平行恢复系统、后台服务或数据库。

## 当前状态

- 当前基线：`main = 9194ed2`（工单 477 · PR #478 已合并）；PR #479 已合入该主线，正式进程仍未更新。
- 已确认缺陷（2026-11-29 复查）：
  - A-05 16 条中 7 条有 505–3050 字 `draft`，结案只看了 `output`；20:37 新增 2 条草稿在 `memories`/`event_stages` 无对应正文。
  - `VERBATIM_RUN=24` 固定字符窗误伤 `238 of my memory vectors`、`412-我看完了.txt`、`hybrid experience matching` 等事实/文件名/技术名词。
  - `unreadable` 非截断格式失败不重试；00:14 的 leet 键名输出直接失败。
  - 质量失败和 `fact_mismatch` 后 checkpoint 前进，`manual-review`/`update-pending-review` 只写不读。
  - `experience-memory-failures.jsonl` 是 `FAILURES_KEPT=20` 环形；`recall-diagnostics.jsonl` 是 200 行环形，H-8 把两者长度当窗口/当前故障。
  - H-8 用 `failure` 字段统计降级，漏掉 14 行 `degraded`；H-9 用 `failures_kept` 当草稿数，和 H-8 重复计同一文件。
- 复用：`ExperienceMemory._save_entry/_save_update/_fix/_apply_deferred`、`experience-memory.jsonl` 既有账本、`manual-review`/`update-pending-review`、`scripts/p6_s2_recover_history.py`、`experience_recoveries` 表、H-8/H-9 报告结构、P7 健康页。
- 不新增：独立恢复服务、独立数据库、独立审阅页面、第二套日志。

## 修复范围

1. **A-05 纠错与保全**：撤销错误结案；把失败日志中仍有草稿的记录幂等导入既有 `experience-memory.jsonl` 待恢复状态；保留原始失败日志，不删除、不清空。
2. **逐字门**：保留“不抄整句”的目标，改为事实感知检查：数字、PR 编号、文件名/路径、URL、短引用不参与逐字判定；英文按连续词数、中文按字符数判断整句复制。
3. **格式失败**：对非截断的 `unreadable` 做一次受限格式修复重试，复用 `_request`/`_fix` 的既有调用与预算；不无限重试。
4. **恢复闭环**：质量/事实失败写持久 `recovery-state`；被质量门拒绝的原稿保持 `needs-review`，不得自动原样落库；事实修复可自动消费。条目/更新使用稳定唯一键，无法自动则进入可见 `needs-review`/`needs-source`；单条失败不阻塞正常整理。
5. **H-8/H-9**：明确日志保留窗口与生命周期上限；区分请求/格式/质量/事实失败；读取 `degraded`；旧 schema 标“原因不可考”；H-8 与 H-9 不重复计同一批；H-9 读最近一次整理结果、待处理/已恢复/已覆盖；报告运行代码版本与进程启动时间；已解决项按状态退出告警。
6. **判官超时**：仅用现有诊断与 S4 数据评估，不扩 timeout、不改召回策略；需要独立实验的事项单列，不阻塞本单。

## 验收步骤（Lan 在 Windows 上做）

1. 用 `veil-lab` 隔离预览打开 Brain → 健康，确认 H-8/H-9 显示统计窗口、失败类型、待处理/已恢复/已覆盖，不再把同一批 20 行显示成两个当前故障。
2. 打开记忆监控/关系与成长，确认 A-05 条目已撤销“已结案”，能看到待恢复/已覆盖/待人工的清单；已恢复内容没有重复写入。
3. 在隔离聊天里发一段包含英文技术名词、文件名和数字的对话，等自动整理后确认故事写入且不因保留事实被拒绝；重启隔离预览后待处理记录仍在。

## 施工进度

- [x] 回归覆盖：新增 `tests/test_a05_experience_recovery.py`，覆盖事实/文件名/数字、抄写拒绝、checkpoint 后恢复、幂等、环形淘汰、格式重试、fact_mismatch、重启后待处理。
- [x] 逐字门事实感知 + 格式失败受限重试。
- [x] 持久恢复状态、受质量门约束的自动消费、稳定幂等键；`scripts/p6_s2_recover_history.py` 增加 `audit_recovery()` 读取同一账本。
- [x] H-8/H-9 口径、`degraded`、旧 schema 原因不可考、恢复积压与运行身份。
- [x] 隔离链路验收（10 场景）：相关 174 项通过；VEIL Lab run `a05-chain2-20261129-20261129T213526` 真实 Store/Memory/EventMemory，mock，正式数据 0 改动；实际恢复 `268d1c729ac5`，事实故事写入 `0638c4b4566f`；真实 H-8/H-9 扫描跑通。
- [x] PR #479 已开并合入 `main 9194ed2`；Sourcery 实质意见已集中修复，待推送后的 CI/复审；不合并、不部署、不写正式数据。

## 验证结果

- 审查修复后：`tests/test_experience_memory` + `test_a05_experience_recovery` + `test_p5_health_period_orphans` + `test_p6_s2_write_and_recovery` + `test_p4_p5_brain_routes` + `test_p7_s4_console` + `test_prompt_registry` + `test_p6_s1_deterministic_fixes`：**175/175 OK**。
- 追加交叉回归：受影响模块组合 116/116；备份恢复/Brain 路由/P7 控制台 42/42；`compileall` 通过。
- 完整套件（2688 项）仍有既有失败：`test_maintenance`（本机 gh/交付环境）、冷备份 `desktop-data` 清单、真实 opencode 环境；已在未改动的 `veil-agent` 基线复现其中 4 项，未归因本单；本单引入的 prompt registry 内联提示词失败已修复并通过。
- VEIL Lab `a05-chain2-20261129-20261129T213526`：真实 Store/Memory/EventMemory + mock 模型；20:37 第一条草稿写入 `268d1c729ac5`；事实故事（238 / PR #469 / 412-我看完了.txt / hybrid experience matching）写入 `0638c4b4566f`；20:37 第二条与 23:53 在隔离副本判为 covered；旧 7 条进入 `needs-source`；正式 `data/peter` 0 改动。
- H-8/H-9 实跑（隔离副本）：H-8 显示 203 轮、检索降级 14（其中 14 次是判官失败，已包含在判官失败中）、判官失败 30（可归因 14 / 不可考 16）、经历整理窗口失败 20（请求 6 / 截断 3 / 格式 1 / 质量 10 / 事实 0）、待处理 7（见 H-9）、已恢复 1、已覆盖 2；H-9 显示最近一次整理 `checkpoint` 写入 1、待处理 7、运行代码 `e1eb35b`、进程启动时间。H-8 的状态计数按**不同行**为 30（14 降级与判官失败重叠，不加总），未把 10 条质量待处理重复计为第二个当前故障。
- 未执行：正式数据恢复、正式进程重启、部署、合并、结案。
