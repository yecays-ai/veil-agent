# P7-S4 · Brain 管理界面、H-8 自动体检与细粒度诊断验收

- 工单：475 · P7-S4（Issue [#475](https://github.com/yecays-ai/veil-agent/issues/475)）
- 基线：`main = 6372256`（工单 473 · PR #474 已合并）
- 分支 / worktree：`ticket/475-p7-s4` / `worktrees/475-p7-s4`
- 状态：开发与开发侧自动验收完成，待 PR 审查；未合并、未部署、P7 默认关闭。

## 1. 交付内容

| 能力 | 实现 | 验证 |
| --- | --- | --- |
| P7 开关组与实时生效态 | `veil/brain/p7_console.py:experience_injection_status`、`/api/brain/experience-injection` GET/POST、`workspace-brain.js` 记忆监控 P7 卡片 | 设置 revision、409、持久化、生效态（关闭 / 无已确认 / N 条可触发） |
| 经验卡片完整溯源 | `p7_console.experience_detail/_history`、关系与成长卡片新增分类/证据/原因/例外/统计/实践/修订 diff/锁定/确认/否决/过时/恢复；候选全量分页（不再截 200 条） | `tests/test_p7_s4_console.py` |
| 反馈查看、逐条撤销与永久删除 | `read_active_rows/remove_events/purge_events`：逻辑撤销可恢复；永久删除原子重写内容并保留无正文墓碑，备份恢复过滤；派生状态失败返回 503 + 待恢复标记 | 删除/恢复/永久删除、备份不复活、同步失败可恢复 |
| 召回与注入真实诊断 | `/api/brain/p7-recall`、`p7_console.recall_diagnostics`、召回页 P7 面板；保留发送时正文/状态并并列当前状态，候选级匹配/过滤/预算/送达/反馈 | Lab 真实 `Chat._send` + 单测历史快照/候选诊断 |
| H-8 九项自动体检 | `p7_console.health_checks`、`brain_health.py` H-8 `p7_checks`、健康页渲染 | 合成 9 类故障逐项报出；干净夹具 9/9 good |
| 路由与配置/费用 | `desktop/main.cjs` 白名单、`/api/config/overview` 已有 P7 配置项、费用分类 `p7_experience_gate` | 桌面 79/79（含新增路由/UI 9 项） |

## 2. 自动验收证据

### 2.1 Python

```bat
cd worktrees\475-p7-s4
set PYTHONPATH=tests
..\..\veil-agent\.venv\Scripts\python.exe -m unittest ^
  tests.test_p7_s4_console tests.test_p7_s3_evidence_feedback_loop ^
  tests.test_p7_s1_experience_provider tests.test_p7_s2_experience_matching ^
  tests.test_p7_s2_head_semantic tests.test_p7_s2_chat_review ^
  tests.test_p7_s2_head_backup tests.test_p6_s6_3_cognitive_consolidation ^
  tests.test_tool_budget tests.test_prompt_registry tests.test_chat ^
  tests.test_autonomy tests.test_brain_backup
```

结果：**310/310 通过**（S4 单模块 9 项）。

### 2.2 桌面

```bat
node --test desktop\tests\*.test.cjs
```

结果：**79/79 通过**，其中 `p7-s4-console.test.cjs` 4 项覆盖路由白名单与源码契约，`p7-s4-render.test.cjs` 4 项实际渲染 Brain Home P7 卡片、关系与成长溯源按钮、召回诊断与 H-8 P7 体检。

### 2.3 VEIL Lab 隔离运行

- run：`veil-lab/runs/p7-s4-console-20261129T033623`
- 快照：`peter-20261127T170245 / r5`；mock；¥0；正式目录 0 改动。
- 代码覆盖：S4 分支 `veil/` 213 文件，manifest `a1ff169bf73c4b02d6a7b71bf9ac518395fb5960a7417d92211a67b9973aa3c3`。
- `run verify`：**通过**；44/44 工具；`relationship_base` 模块加载（与 S3 相同：在隔离副本内使用 1 条明确标注的合成关系底色夹具，不改正式快照/配置，不放宽断言）。
- 生产链路探针（`run/reports/s4-probe.json`）：
  1. 用 run 副本内真实记忆计算证据指纹，确认 1 条已确认经验可注入；
  2. 真实 `Chat._send` 触发 `memory.experience` 注入，`_turn_p7_injected` 含 `exp-lab-s4`；
  3. 账本写入 `pending_delivery` / `delivery_sent`；
  4. `p7_console.experience_injection_status` 返回 `enabled_ready`；
  5. `recall_diagnostics` 读到该请求的 `injected` + 送达事件；
  6. `feedback_view` 8 条有效；删除 1 条→7 条有效/1 条已删除，恢复→8 条有效；
  7. `health_checks` 9 项、0 告警（干净夹具）。
  8. 另运行一次完整 `brain_health.run_health_scan`，H-8 实际携带 `p7_checks` 9 项且全部 good（`run/reports/s4-h8.json`）。

### 2.4 H-8 故障注入

`tests/test_p7_s4_console.py` 用合成文件同时注入：否决复活、跨角色账本、重复 event_id、pending 超时、连续负面、P7 费用超预算、异常注入率、配置 revision 缺失、账本写入失败日志。结果 9 项全部报出，错误/提醒分级与处理入口齐全。

## 3. 数据安全

- 反馈删除不物理删行，追加 `feedback_removed` 墓碑；恢复追加 `feedback_restored`。备份/恢复按 `idem_key` 合并，删除状态不会复活。
- 删除后 `sync_feedback_stats` 按有效事件重算；`objective_corroboration` 候选若失去两次独立成功/承诺依据，自动降为 `uncertain` 并标记复核。
- 未触碰正式 `data/peter`、正式配置或正式 Peter；未调用真实付费接口。

## 4. 已知边界

- P7 默认关闭；本单只做管理与诊断，不做 P7-S5 的 10 场景回复质量验收。
- 备份 generation 检查按配置 revision、账本 schema 与可选 `p7-backup-generation.json` 交叉核对；不改造现有备份格式。
- 关系底色模块的 Lab 验证使用隔离合成夹具，原因与 S3 验收记录一致。
