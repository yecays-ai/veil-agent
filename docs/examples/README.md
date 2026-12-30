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
