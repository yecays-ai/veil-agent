# HANDOFF

> 更新：2026-11-30 · PR #482 协作规则维护，基线 `d3516eb` · P8 PR #481 已合并，待真实 API 隔离验收。
>
> 部署状态、阶段结论与验收入口只以 [STATUS.md](STATUS.md) 为权威来源，本文件不重复记录。

## 当前停点（工单 479）

- 已完成：客观缺陷修复；经验资格、关系语义、召回联想、故事重写和短期便签的最小减法；桌面/配置/提示词/测试同步清理。
- 保留硬边界：来源真实性、敏感过滤、Lan 否决/锁定/删除、预算、权限、送达确认、幂等和恢复。
- 兼容处理：旧经验/反馈/便签数据不迁移不删除；旧试用账本可读但没有生产调用入口；调度器已抽为通用后台 tick，仍服务经验整理和向量维护。
- 当前验证：Python 受影响组合 **883/883**，桌面 **79/79**，compileall 通过。Lab `peter-20261127T170245/r9` 的 run `p8-memory-closure-final-20261130T194006` `verify` 通过并完成 mock chat；报告为 `veil-lab/runs/p8-memory-closure-final-20261130T194006/reports/latest.md`。
- 未执行：正式数据操作、ACL 调整、付费 API、正式进程启停/部署。

## 下一步（工单 479）

1. PR #482 合并后（含凭据读取小修、记忆异常日志及 Ombre 旧估算清理），复用 VEIL Lab 准备 P8 多日真实 API 生活模拟，先确认方式与费用预算，由 lan 授权后运行。
2. 正式数据恢复、ACL、正式进程重启/部署与付费 API 仍需单独授权。

## 上一停点（工单 478）

- **A-05 结案已撤销**：`docs/ACCEPTANCE.md` B-3 改为“原结案已撤销 · 待恢复授权”；原 `out_len=0` 只统计 `output`，漏掉 7 条 `draft`。
- **代码修改**：
  - `veil/brain/experience_memory.py`：事实感知逐字门（`_mask_facts` / `_ascii_word_grams` / `_cjk_prose_windows`）、一次格式修复重试、`manual-review`/`update-pending-review` 的 `recovery-state` 持久账本、`_ensure_recovery_ledger` 旧草稿保全、`_recover_pending`/`_recover_item` 自动消费、覆盖判定与幂等。
  - `veil/brain/event_memory.py`：`missing_facts()` 供事实修复复用。
  - `veil/brain/brain_health.py`：H-8 显式保留窗口/上限、判官原因分组、`degraded`、旧 schema 不可考、恢复积压分离；H-9 读最近一次整理、待处理/已恢复/已覆盖、运行代码与进程启动时间。
  - `veil/prompts/registry.py` + `veil/prompts/defaults/memory.experience.format_repair.md`：格式修复提示词入注册表。
  - `scripts/p6_s2_recover_history.py`：`audit_recovery()` 读取同一份恢复账本，`--audit` 一并输出。
- **审查修复**：拒绝草稿不再绕过质量/密钥门；同批条目保留原始稳定序号；更新审核与恢复状态统一键；旧失败日志每轮幂等补账且读取失败不落永久完成标记；格式修复按调用结构返回并受每日预算约束；H-8 补齐嵌套回退/旧 failure/运行失败，H-9 按恢复时间关闭已解决告警，运行版本钉在进程加载时。
- **验证**：工单原定 8 模块 **175/175**，受影响组合 116/116，备份/Brain/P7 42/42，compileall 通过。修复前 VEIL Lab run `a05-chain2-20261129-20261129T213526`（快照 r5、mock、正式数据 0 改动）保留为旧证据，不作为审查后链路通过声明。
- **未执行**：正式数据恢复、正式进程重启、部署、结案；PR #479 已合并，正式操作仍需 Lan 授权。

## 下一步（工单 478）

- PR #479 已合并；正式数据恢复/重启前单独申请授权。判官 timeout 留待实际验收观察。

## 独占文件（工单 478）

`veil/brain/experience_memory.py`、`veil/brain/event_memory.py`、`veil/brain/brain_health.py`、`scripts/p6_s2_recover_history.py`、`veil/prompts/registry.py`、`veil/prompts/defaults/memory.experience.format_repair.md`、`tests/test_a05_experience_recovery.py`、`tests/test_experience_memory.py`、`tests/test_p5_health_period_orphans.py`、`tests/test_p6_s2_write_and_recovery.py`、`docs/tickets/478-a05-experience-recovery.md`、`docs/reports/a05-experience-recovery-audit-20261129.md`、`STATUS.md`、`HANDOFF.md`、`docs/ACCEPTANCE.md`。

## 上一停点（工单 475 · P7-S4）

- PR #478 已合并为 `9194ed2`，未部署、P7 默认关闭；正式运行目录仍为 `d7fe9ec`。详见 `STATUS.md` / `docs/ACCEPTANCE.md` B-19。
