# HANDOFF

> 更新：2026-11-29 21:35 +08:00 · 基线 `main = e1eb35b` · 分支 `ticket/478-a05-experience-recovery` · worktree `worktrees/478-a05-experience-recovery` · 工单 478 A-05 恢复与 H-8/H-9 口径修复开发完成，PR #479 待审查/CI
>
> 部署状态、阶段结论与验收入口只以 [STATUS.md](STATUS.md) 为权威来源，本文件不重复记录。

## 当前停点（工单 478）

- **A-05 结案已撤销**：`docs/ACCEPTANCE.md` B-3 改为“原结案已撤销 · 待恢复授权”；原 `out_len=0` 只统计 `output`，漏掉 7 条 `draft`。
- **代码修改**：
  - `veil/brain/experience_memory.py`：事实感知逐字门（`_mask_facts` / `_ascii_word_grams` / `_cjk_prose_windows`）、一次格式修复重试、`manual-review`/`update-pending-review` 的 `recovery-state` 持久账本、`_ensure_recovery_ledger` 旧草稿保全、`_recover_pending`/`_recover_item` 自动消费、覆盖判定与幂等。
  - `veil/brain/event_memory.py`：`missing_facts()` 供事实修复复用。
  - `veil/brain/brain_health.py`：H-8 显式保留窗口/上限、判官原因分组、`degraded`、旧 schema 不可考、恢复积压分离；H-9 读最近一次整理、待处理/已恢复/已覆盖、运行代码与进程启动时间。
  - `veil/prompts/registry.py` + `veil/prompts/defaults/memory.experience.format_repair.md`：格式修复提示词入注册表。
  - `scripts/p6_s2_recover_history.py`：`audit_recovery()` 读取同一份恢复账本，`--audit` 一并输出。
- **验证**：相关 174 项通过（experience / A-05 / health / P6-S2 / P4P5 / P7-S4 / prompt registry / P6-S1）；VEIL Lab run `a05-chain2-20261129-20261129T213526` 真实 Store/Memory/EventMemory，mock，正式数据 0 改动；隔离副本实际恢复 20:37 一条到 `268d1c729ac5`，事实故事写入 `0638c4b4566f`；真实 H-8/H-9 扫描跑通。完整套件仍有既有 `test_maintenance`、冷备份 `desktop-data`、真实 opencode 环境失败，未归因于本单。
- **未执行**：正式数据恢复、正式进程重启、部署、合并、结案；等 PR 复审和 Lan 授权。

## 下一步（工单 478）

1. 提交 PR（不合并），跑 CI，按 `pr-review` 处理实质意见。
2. PR 打开后暂停，把 PR 链接、CI、隔离验收结果交给 Lan；不自动合并。
3. 正式数据恢复/重启前单独申请授权；不在未授权时写 `data/peter`。
4. 判官 timeout 仅列为待验证项，不阻塞本单。

## 独占文件（工单 478）

`veil/brain/experience_memory.py`、`veil/brain/event_memory.py`、`veil/brain/brain_health.py`、`scripts/p6_s2_recover_history.py`、`veil/prompts/registry.py`、`veil/prompts/defaults/memory.experience.format_repair.md`、`tests/test_a05_experience_recovery.py`、`tests/test_experience_memory.py`、`tests/test_p5_health_period_orphans.py`、`tests/test_p6_s2_write_and_recovery.py`、`docs/tickets/478-a05-experience-recovery.md`、`docs/reports/a05-experience-recovery-audit-20261129.md`、`STATUS.md`、`HANDOFF.md`、`docs/ACCEPTANCE.md`。

## 上一停点（工单 475 · P7-S4）

- PR #476 已合并为 `e1eb35b`，未部署、P7 默认关闭；S5 未施工。详见 `STATUS.md` / `docs/ACCEPTANCE.md` B-18。
