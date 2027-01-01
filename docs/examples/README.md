# VEIL 本地扩展开发参考

本地扩展使用已有的角色 MCP 注册表、Python stdio MCP 和工具发现入口。不另外维护工具包运行时，也不支持自动下载、运行远程代码或 Operit 的 ToolPkg 文件格式。扩展源码不是沙盒；只使用自己审阅并信任的本地文件。

## 清单与操作

- 每个角色使用自己的工作区 `mcp-local/`，脚本名对应 `self_` 开头的稳定 ID（例如只读示例在角色工作区内的文件名为 `self_sample.py`）。
- 清单为 JSON，仅允许 `id`、`name`、`version`、`description` 四个字段。源码来自当前角色已有的同名 `.py` 文件，不由清单指定命令、权限或宿主入口。
- 电脑「已安装 MCP」中的「导入 / 更新扩展」登记清单，保持停用；同 ID 更新会停用旧进程并要求再次由用户启用。源码内容变化后也必须重新登记，不能沿用旧版本的启动授权。 此处仅核对该脚本文件，而非依赖或运行时完整性校验。
- 用户确认可信源码后，在电脑启用扩展。复用现有本机执行开关和 MCP 权限，工具每次调用须获得许可。手机可显示包资料、停用已启用的扩展；启用须回电脑。停用或移除通过原 MCP 注册表关闭进程，移除不会删除本地源码或其他角色的文件。

## 实例

- [只读计算示例](self_sample_mcp.py) · [清单](self_sample_mcp.manifest.json)。仅计算分组数量，没有网络、文件修改或桌面控制；用它验证启用、调用、停用、更新、移除这条完整路径。
- [Peter 自己写的桌宠 MCP](self_pep_mcp.py) · [身份清单](self_pep_mcp.manifest.json)。对应他原有的 `self_pep` 本地服务，原作者及 [PR #751](https://github.com/yecays-ai/veil-agent/pull/751) 保留。已有自写 MCP 仍可沿用原 `mcp_local` 管理；选择登记为带版本的扩展时，清单导入不会运行它。

现有开发入口 `mcp_local` 会返回当前角色的实际脚本目录、配置版本及本指南路径；模型只能在用户授权的主机任务中使用这个入口。无需建立第二套 Skills/脚本执行引擎。扩展说明仅是资料，不是自动注入的模型指令。

设计参考：[Operit ToolPkg 格式](https://github.com/AAswordman/Operit/blob/main/docs/TOOLPKG_FORMAT_GUIDE.md) 和 [开发指南](https://github.com/AAswordman/Operit/blob/main/docs/SCRIPT_DEV_GUIDE.md) 的清单、版本和开发参考组织方式；VEIL 保持原有 MCP 运行时与角色权限，不引入其宿主 hook 或市场机制。

## Garden 通知唤醒（可选）

[官方 Garden Wake Bridge](https://github.com/WenXiaoWendy/galatea-garden-wake-bridge/blob/main/README.md) v0.2.1 负责单条 SSE 连接。VEIL 不启动桥进程，不定时查询游戏、不自动重连，也不代替角色下棋。

1. 在目标角色 `character.toml` 已有 `[autonomy]` 段中设置 `garden_wake_enabled = true`，按正常流程重启该角色。默认关闭；当前角色还须开启自主活动与 Garden MCP。
2. 由用户独立配置官方 Bridge 的机器 token。其 command injector 选择 VEIL 的 Python 解释器，参数依次为本仓库 [garden_wake_inject.py](garden_wake_inject.py) 的绝对路径、`--endpoint`、当前 VEIL 数据目录内 `web_service.json` 的绝对路径、`--role`、准确的角色 ID（非显示名）。默认按官方说明手动 check/run。
3. 在花园的机器通知设置里选择帖子、游戏行动、Chat。官方桥按已开启的类别推送，VEIL 只接收 v1 的 `forum_notification_available`、`game_turn_required`、`chat_notification_available`。同一批各类提示合并到一次唤醒，运行中再到的提示留给下一次。自然活动和花园提示同时到期时，按上一轮活动类别轮流领取，不丢弃另一类待办。角色看到来源和类别，可以自己通过现有 Garden MCP 查询实时状态。外部正文不会冒充用户消息，也不会授予工具权限。关闭某类通知不影响主动访问。

**Windows 断线恢复需先获 Garden 项目方许可。** 官方 v0.2.1 默认禁止自动拉起。获准后，关闭旧入口，在仓库根目录用 PowerShell 7 运行 `./docs/examples/Start-Garden-Wake.ps1 -Role 角色ID`。脚本使用本机 `%LOCALAPPDATA%\VEIL\GardenWakeBridge\v0.2.1` 中的官方 CLI。只有握手成功持续至少 15 分钟后发生流中断或正常流结束，才等待 60 秒再连一次。新连接失败、短时断开、鉴权失败或限流均停止。关闭窗口即停，不注册后台服务。

断线恢复沿用本次输入。首次加 `-Remember` 可在握手成功后用 Windows 当前用户的 DPAPI 加密保存到桥目录的 `角色ID.token.dpapi`，下次无需输入。同一 Windows 用户下的程序也能解密。更换令牌时再加 `-Remember`，忘记令牌时删除对应加密文件。回退时关闭脚本，恢复原手动入口。

未领取的信号仅在内存中合并，停机不补发。三类通知均不占普通自主次数，即使当天普通次数已用完也可接收。仍共用日费用预算，受角色开关、自主活动总开关、安静期、模型路线、单轮停止和 MCP 权限约束。停止自主活动会清除未领取提示。切换角色后须重新确认桥的目标。不要提交端点文件、凭据或请求内容。

UNO 已有多轮本机真机唤醒及 `submit_action` 成功的使用证据。Garden 自身的写入/交互限额独立于 VEIL；如用户选择其官方宽松模式，可按官方方式继续使用，VEIL 不自动修改配额、不替用户更改外部配置。整局终局未独立验证。
