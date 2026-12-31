# 备份与恢复（Windows）

## 备份了什么

- 项目里的 `data\`（聊天、费用账本、Brain 记忆与事件、授权、长期任务、workspace……）、`characters\`、`persona\`、`.env`。
- 桌面版自己的设置：`%APPDATA%\VEIL Desktop\desktop.json`（窗口位置和主题等）。当前聊天壁纸保存在浏览器本地存储里，不在这份备份中。
- 不备份：`%APPDATA%\VEIL Desktop\attachments`（附件缓存，原件在 `data\<角色>\media`，已被备份）、`session-data`（浏览器缓存）、`.venv`、`.deps`、桌面 exe（都可重新生成）。
- 不备份的运行残留：`data\web_service.json`、`data\` 与 `data\<角色>\` 下遗留的 `*.tmp`、锁文件和运行日志。已退役的角色反馈日志 `data/<角色>/experience-feedback.jsonl` 和旧小红书侧车的私有运行目录 `data/<角色>/xiaohongshu/` 不再备份或恢复，不改现有原件；工作区内同名用户文件保留。

## 备份放哪里

在 `.env` 里加一行（路径必须在项目目录之外，建议另一块磁盘）：

```
VEIL_BACKUP_DIR=X:\VEIL-backups
```

手动备份：先退出 Peter，再运行 `.venv\Scripts\python.exe -m veil.system.backup_restore create --destination "X:\VEIL-backups"`。

`data/<角色>/models.json` 保存模型清单、自定义模型的协议/模态能力，以及内置模型的页面覆盖项；内置模型的基础配置仍来自 `characters/<角色>/character.toml`。旧版曾把内置模型的协议补充项保存到 `model-protocol.json`；当前版本不再读写它，旧 schema 1 冷备不会自动导入，恢复前请在隔离副本核对模型设置。恢复前保留现有数据，不要用旧备份覆盖更新后新增的聊天或记忆。
## 更新前自动备份

双击 `update-main.cmd` 或 `update.bat` 时：

1. 先检查有没有新版本；已经是最新就不备份。
2. 有新版本时，先退出 Peter，更新程序会备份到 `VEIL_BACKUP_DIR`。
3. 备份失败（没设置位置、磁盘空间不足、位置不可用……）就**停止更新**，屏幕写明原因；你的程序和数据都没有被改动。
4. 只有 `update.bat` 支持显式传入 `--skip-backup`；屏幕会写明「没有备份」。

## 恢复

日历以各角色的 `calendar.sqlite3`（v5）为准。旧文件随冷备保留，不合并回新库。只有[旧文件](../veil/life/calendar_db.py)而没有新库时，启动日历和恢复都会停止。请保留原件，在隔离副本上用 `865e063b` 完成首次转换，核对日记归档、记录、修改历史、打卡、心情、经期、提醒、撤销和删除存档，再重新冷备。不要用转换副本覆盖后来已有新写入的库。

```powershell
$backup = "X:\VEIL-backups\VEIL-Agent-Backup-实际时间戳"
.venv\Scripts\python.exe -m veil.system.backup_restore verify --backup $backup
.venv\Scripts\python.exe -m veil.system.backup_restore restore --backup $backup --target "D:\VEIL-recovery" --replace
```

- 桌面版设置只在「桌面版没有运行，并且当前位置还没有这些文件」时写回原位置；否则放进恢复目录所在文件夹里新建的 `restored-desktop-data-*` 文件夹，屏幕会写明；要使用就先完全关闭 VEIL，再手动复制进 `%APPDATA%\VEIL Desktop`。恢复不会覆盖正在使用的桌面配置。
- 整份恢复会把现有数据移入安全副本，再安装备份。备份后新增的聊天、记忆和事件不会自动合并到恢复后的库；须保留安全副本，用能读对应数据格式的版本离线核对后再取回。恢复 Brain 数据时用完整冷备一并恢复数据库和后台整理检查点，不单独替换数据库。费用账本会自动与恢复前的账本对账，补回备份之后的花费（见 docs/data-repair-and-ledger.md）。供应商已收的费用不会撤销，恢复后请用 `/cost` 核对今日与本月花费。

旧整理工具 `desktop_tidy` 的独立恢复脚本已退役。若历史备份仍有 `desktop_tidy_runs.jsonl` 或旧整理回收目录，先在隔离副本中使用 [历史恢复工具](https://github.com/yecays-ai/veil-agent/blob/322d299cb4833794db0a34f1b7f4d14b020380fa/scripts/restore_legacy_tidy.py) 的 dry-run 核对，再决定恢复；保留原始记录和文件。

备份创建、校验只检查文件完整性。恢复前会核对每个长期任务的最后状态；仍有非空 `pending_action` 时请先使用 [旧版本 322d299c](https://github.com/yecays-ai/veil-agent/tree/322d299cb4833794db0a34f1b7f4d14b020380fa) 离线核实未确认操作。仍含旧 `tool_events` 的任务或三元模型路由参数，先用 [旧版本 41d7e65b](https://github.com/yecays-ai/veil-agent/tree/41d7e65b791946e0cf0abf395bcbb3b1af46b89f) 在隔离副本中整理为现行进展与四元路由，再恢复；原始记录保留。现行任务的真实工具回执仍由统一账本保留。

旧版 Dream 使用 `experience-memory.jsonl` 的 checkpoint 游标。停机冷备后，先在同一份隔离聊天副本上用旧版和现版核对待处理消息；仅将旧游标已越过而新扫描重新出现的消息 ID 和**当前版本指纹**一次性写入 `processed_chat`，确认待处理 ID 与版本完全一致后再升级。不要把仍待处理的消息标为完成，也不要修改原聊天账本。

- 旧格式备份保留原样，使用对应历史版本离线恢复。升级仍在使用的旧库时，先停实例并冷备；历史提交 `55d371f5` 可核对旧迁移标记及 Brain 完整性，但不保证把所有历史 TEXT 卡无损转换为当前格式。新版本拒绝未完成升级的角色，不重建空库、不覆盖原件。
- 尚有 `story_pending` 的旧事件须在旧版独立副本中用 `uncovered_stages_map` 与 `resolved_event_body` 将有效故事保存为 `events.story`，在现有事务内去掉 `story_pending/dirty`；归档卡本身、阶段、来源、历史版本及覆盖证据保持原样。确认有效正文、归档恢复、来源回查和指纹后才启用新版本。此过程不调用模型，不作为日常运行路径。
- 已迁移的原始备份文件无需再导入；保留 SQLite 内已有回执及历史，完整的新角色直接创建当前库。

旧聊天收藏若仅留在 `chat.jsonl` 的 `favorite: true`，先在冷备隔离副本比对 `message-processing.jsonl` 的用户收藏/取消收藏事件。只为尚无用户收藏状态的可见消息补写一次 `favorite`（`actor=user`、原消息 ID、转换时间、`announce=false`）；不覆盖新状态或用户取消记录，不伪造旧收藏时刻，不修改聊天原文。确认 ID 集合一致后再恢复；如果已存事件集合一致，无需转换。

## 恢复被打断了怎么办

症状：启动 Peter 时提示「检测到未完成的备份恢复」。这是保护：数据目录可能是半恢复状态，程序不会使用它。

1. 先完全关闭 VEIL，不要删除任何 `*.before-restore-*` 文件夹。
2. 提示里写了「你原来的数据保存在：……」，那个文件夹就是你被替换之前的真实数据，请保留。
3. 按提示里的命令再运行一次 `restore --replace` 完成恢复。再次运行后可能又多出一个 `*.before-restore-*`：里面可能只是上次中断时的半恢复内容；**最早的那个才是你原来的数据**。程序不会删除其中任何一个。
4. 确认 Peter 能正常使用、数据都在之后，再自己决定是否清理安全副本。

## 看看哪些东西在堆积

`.venv\Scripts\python.exe -m veil.system.backup_restore usage` 只统计数字，不删除任何东西：旧版留下的 `memory.backup-*`、遗留 `.tmp`、`*.before-restore-*` 安全副本、备份位置里的备份和中断留下的临时目录。


### Brain 数据随整份冷备恢复

冷备包含每个角色的 Brain 数据库。已有目标的 SQLite 永久删除标记会在安装备份前应用，避免快照复活已删除的内容。全新目标没有更新的删除依据，恢复只知道备份当时的状态。仍含未迁移旧事件账本的布局不再支持；使用当前事件已迁入 Brain 的冷备。

旧单库和 bundle 不属于冷备格式。单库仍可用 Brain 的只读 check / inspect 查看与核验；不要把单个旧库覆盖到角色目录。
