# P7-S3 · PR #474 审查修复与隔离验收记录

- 工单：473 · P7-S3 四级证据晋升、自主判断与反馈演化闭环
- 分支 / worktree：`ticket/473-p7-s3-evidence-feedback-loop` / `worktrees/473-p7-s3`
- 基线：`main = 64fa112`（工单 471 · PR #472 已合并）
- PR：[#474](https://github.com/yecays-ai/veil-agent/pull/474)
- 结论：审查实质问题集中修复完成；定向 12 模块 **299/299** 通过；VEIL Lab 隔离 `run verify` 通过（44/44 工具、正式目录 0 改动）；未合并、未部署、未动正式数据。

## 1. 审查意见归并与处理

PR #474 共 46 条行内评论（Sourcery 30 条、CodeRabbit 16 条），归并为 12 类实质缺陷。逐类处理如下。

| # | 审查类别 | 涉及评论 | 处理 |
| --- | --- | --- | --- |
| 1 | 试用副作用与工具归属：试用可能执行写文件/外部操作；工具结果被无差别归因 | S0/S41/S42/S45/S17 | `is_low_risk_trial()` 现在要求候选声明 `trial_tool` 且必须是 `READ_ONLY_TOOLS` 中的真实只读工具；工具结果只在执行器显式给出 `experience_ids`/`trial_id` 时写入；试用结果只在声明的 `trial_tool` 实际执行时归因；工具步骤补检也会登记待送达与试用状态。 |
| 2 | 试用预留、重试与毕业：并发重复试用、取消后无法再试、生产路径无法毕业 | S5/S15/S16/S18 | `reserve_trial()` 在账本写锁内原子占位；取消释放占位并允许重新选择；未渲染/被预算裁掉的占位主动取消；`adopt` + 真实 L1 用户证据写入 `trial_outcome` 并触发毕业；未验证候选分页扫描到 2048 条。 |
| 3 | 反思越权、幂等与原子性：可操作未注入经验；并发/崩溃重复计数 | S1/S7/S40 | `record_experience_reflection()` 接收本轮注入/试用 ID，拒绝集合外经验；`operation_id` 与状态变更同一边界提交；账本写入失败时回滚已应用的状态/草案并返回可重试错误，避免“状态已改、账本缺失”。 |
| 4 | 证据归因：无关工具、伪造 `chat:` 引用被当作支持 | S4/S29/S35/S42 | 工具结果必须带显式经验/试用关联；反射来源只做格式校验，`chat:` 引用不再进入认知更新的 `batch_refs`，不能凭前缀获得“用户来源”资格。 |
| 5 | L1 证据与终态：非用户证据、聊天角色缺失、未完成承诺/长任务被计为结果 | S23/S24/S28/S44 | `inspect_ref_tier()` 校验实际发言人，移除“仅凭聊天来源”的 L1 回退；`_chat_lookup()` 返回 `role`；`long_task`/`ongoing` 仅在完成/失败/逾期等终态才授予 L2。 |
| 6 | 锁顺序与并发计数：账本互斥锁与角色写锁死锁；计数器丢失/回退 | S9/S10/S31/S38 | 账本追加统一为“角色写锁 → 账本互斥锁”，结算路径不再持有账本锁等待写锁；验证计数改为按账本事件重算；连续负面计数在较新的正向事件后重置，不再取磁盘旧最大值。 |
| 7 | 崩溃恢复：工具结果、试用结果、自主结果、长运行送达丢失 | S3/S13/S14/S30/S32/S43 | `reconcile_pending_deliveries()` 在恢复送达后用 `tools.jsonl` 补写工具结果，并按 `autonomy.jsonl` 的 `p7_feedback` 幂等补写 `autonomy_outcome`；本进程内运行不受过期阈值影响；自主“送达”要求真实回复/消息 ID。 |
| 8 | 送达真值与重复计数：一次失败计两次；拒绝/待批准算失败 | S11/S12/S14/S30 | 工具事件存在时自主汇总记为 neutral，避免同一次失败双重扣分；只有实际执行的“失败/出错/结果不确定”计负面，拒绝/取消/待批准不计；无注入经验的自主运行不再写 `*` 占位行。 |
| 9 | 反馈批次截断与消费时序：未展示的反馈被标记已处理；统计先于分析消费 | S26/S27/S34 | 统计结算（`processed_feedback_ids`）与分析消费（`analyzed_feedback_ids`）分离；只对模型实际收到且成功应用的反馈打已分析标记；反馈先排除投递事件再按上限裁剪。 |
| 10 | S3 判决复用与无效证据：按指导复用他人判决；无效批次记忆回退；试用无证据时用自身指导过审 | S36/S37/S39 | 只有 `content_key` 一致才复用 S3 判决；`invalid` 证据直接退出分类、不从旧批次快照恢复；试用毕业必须有独立证据文本，否则保持 `uncertain`。 |
| 11 | 备份/恢复：反馈账本未纳入 bundle | S2 | `experience-feedback.jsonl` 已登记在 `COMPANION_FILES`，恢复按 `idem_key` 去重合并；回归包含备份→恢复不重复断言。 |
| 12 | 长期增长与可观测性：账本全量重读、状态映射无界、写入失败静默 | S19/S21；S6 另计 | 账本幂等键改为按文件尾增量扫描（首次全量、后续只读新增）；`analyzed_feedback_ids`/`reflection_operations` 与 `processed_feedback_ids` 一样封顶；Chat 收尾写账本失败会记录 warning 与诊断字段，不再静默吞掉。 |

### 仍未在本单完成

- **S6（用户可见的反馈查看/删除）**：P7-S3 没有 Brain UI；反馈账本位于 `data/<role>/experience-feedback.jsonl`，禁用 P7 后删除该文件即可清除历史。用户可见的查看、逐条撤销与删除归入 **P7-S4 Brain UI**，不在本单引入临时页面或新工具。该条继续保留在 PR 审查说明中，不声称已解决。
- **S19（账本归档/压缩）**：本次解决了“每次追加都全量重读”的热路径和状态映射无界增长；结算仍按巩固周期扫描一次完整账本（默认低频），尚未做归档/压缩。归入长期运维项，不伪装为已完成。

## 2. 自动验收

### 2.1 定向回归（12 模块，含 P7-S1/S2、P6-S6-3、Chat、Autonomy、备份）

```bat
cd worktrees\473-p7-s3
set PYTHONPATH=tests
..\..\veil-agent\.venv\Scripts\python.exe -m unittest ^
  tests.test_p7_s3_evidence_feedback_loop ^
  tests.test_p7_s1_experience_provider ^
  tests.test_p7_s2_experience_matching ^
  tests.test_p7_s2_head_semantic ^
  tests.test_p7_s2_chat_review ^
  tests.test_p7_s2_head_backup ^
  tests.test_p6_s6_3_cognitive_consolidation ^
  tests.test_tool_budget ^
  tests.test_prompt_registry ^
  tests.test_chat ^
  tests.test_autonomy ^
  tests.test_brain_backup
```

结果：**299/299 通过**（S3 单模块 13 项）。`py_compile` 通过。全程假模型/假数据，零网络、零费用。

S3 新增/加强的回归覆盖：

- 低风险试用：高风险词/未声明只读工具被拒；单次试用、取消后可再试、1 次真实 L1 毕业；
- 并发幂等：8 线程同请求多结果只写一次；崩溃恢复补写工具结果与自主结果，二次协调幂等；
- 长期增长：3000 条历史账本后尾扫描仍保持幂等；状态映射封顶；正向事件重置连续负面；
- 全闭环：2 次客观失败降级 → 巩固生成修订版 → 下轮注入修订正文与例外。

### 2.2 VEIL Lab 隔离请求核验

**首次失败 run（保留为证据）**：`veil-lab/runs/p7-s3-pr474-review-20261129-20261129T005808/reports/latest.md`

- 快照 `peter-20261127T170245 / r5`，mock，¥0；
- 结论：未通过，唯一失败为 `relationship_base` 缺失；当时已确认本分支真实 `Chat._send`、44/44 工具、正式目录前后无变化。

**最终通过 run**：`veil-lab/runs/p7-s3-pr474-review-rel2-20261129T011406/reports/latest.md`

```bat
cd veil-lab
..\veil-agent\.venv\Scripts\python.exe -m veil_lab --json run create ^
  --snapshot peter-20261127T170245 --name p7-s3-pr474-review-rel2 ^
  --config profile.relationship_base.enabled=true
:: 在 run 副本内把 code/veil 替换为本分支代码，run.json 的 code_root 指向该副本
..\veil-agent\.venv\Scripts\python.exe -m veil_lab --json run verify p7-s3-pr474-review-rel2-20261129T011406
```

- 代码覆盖：提交 `51db838`（基于 `18bf81a`），`run/code/veil` 共 212 文件，覆盖清单 SHA-256 `f0d85bf11978e422627ea6dc30b3b4f41f791dc247c7dd42c94d892d1b4f5b56`；
- 结果：**通过**；上下文模块全部加载，`relationship_base` ok；工具 44/44；正式目录 `production_unchanged: true`；无外部通道、无网络、¥0；
- 基线漂移处理：当前正式快照里的唯一关系条目已被语义治理判为 `authority_unverified`，仅开启 `profile.relationship_base.enabled` 也无法渲染。为不修改正式快照/正式配置、也不放宽断言，该 run 在**隔离副本**内加入 1 条明确标注的 `source=lan`、`locked=true` 合成关系底色夹具，仅用于核验模块加载，不写入正式数据，也不作为真实关系内容证据；
- 首次失败的 run 保留，最终 run 的成功不以修改首次报告或验证脚本换取。

## 3. 红线核对

- 未启停正式 Peter、未向正式 Peter 发消息、未写正式 `data/peter`、未改正式配置；
- 未部署、未合并 PR、未提前施工 P7-S4/S5；
- Lab 快照含真实聊天/记忆/密钥，仅本地保存，本报告与 PR 不引用其正文、密钥或绝对路径；
- 正式目录在失败与通过两次核验前后均无变化。
