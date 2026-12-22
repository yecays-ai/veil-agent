# HANDOFF

## 当前接手

- 先查 [STATUS.md](STATUS.md) 的正式版本，再查 [验收清单](docs/ACCEPTANCE.md) 的已验范围和待验项。提交合入、正式进程运行、Lan 真机签收分别记；有新的验证，只更新对应条目，不在此叠写版本日志。
- **Brain / Dream**：12 月 29 日随正常使用回看正式记忆，核对召回是否拿到最新正文、证据是否可回查、Dream 有没有真实整理或正确跳过、故障和恢复是否可辨。不要为验收改写正式旧记忆。若需退回旧程序，用对应升级前完整冷备在隔离副本验证；不要拿升级后的正式库直接喂给旧代码。
- **真机**：用本人 iPhone 验输入/图文顺序、收到与重开后的表现、已读和心笺范围。Lan 已确认实体出纸及 QQ 基本功能，不重复要求签收；细分边界见验收清单。
- **工具与费用**：P6 的实机完整体验仍按 [验收清单](docs/ACCEPTANCE.md) 走；首轮/展开看实际工具定义，计费按同一请求的 reserve、dispatch、settle 核对，不看总余额猜。使用正式账号、付费模型或第三方写操作前，按各自授权范围执行。
- **部署交接**：更新前核对正式源码与目标主线、备份并验证，保留正式机器上已有的打印热修。更新后核对包与源码、后端及手机网关；只记录实测，不把 CI 当上线。
- **原生能力替换**：#684 未合并、未部署；联调方式见下节。

## 原生能力替换联调（候选，未部署）

- **Chrome / Playwright MCP**：固定版 0.0.88，官方七组能力共 72 项，复用现有 stdio MCP，不截工具。Lan 的正式 Chrome 已安装扩展 0.7.0。日常使用配置官方 `PLAYWRIGHT_MCP_EXTENSION_TOKEN` 本机凭据（不要发聊天或入仓）；无需逐个选签，客户端自行新建网页并沿用 Default profile 登录态。只有要接管用户原先已开的特定标签时才需选签，`--resume-session --session-name VEIL` 可恢复同名空闲组。真机用官方 token、官方一次性本机连接页验证新建两个标签、读取普通网页和小红书首页成功；当前 Windows 自动唤起连接页仍超时，显式启动同一连接页可通，尚须解决后验重连。未配置正式 Peter。
- **GitHub 官方 MCP**：使用本机 v1.14.0 stdio，91 项按官方标记在既有入口展开：`github` 57 项只读，`github_write` 34 项写入/未标只读；不把整个目录塞进普通聊天。可执行文件放入 PATH、`.deps/github-mcp-server/` 或 Go bin，否则需安装 Go。实例 `.env` 支持 `GITHUB_PERSONAL_ACCESS_TOKEN`、`GH_TOKEN`、`GITHUB_TOKEN`，不读取旧 `VEIL_GITHUB_READONLY_TOKEN`。只向程序登记的官方启动定义注入凭据，自建同名服务仍用自己的权限。升级保留 MCP 总开关和原有关闭的 GitHub 服务；角色关闭 web 不启动两个官方服务。
- **小红书**：本轮未删除旧专用实现（`xiaohongshu_tools.py` / `xiaohongshu_setup.py` / 独立账号与侧车配置），因为 Lan 正式 Chrome 的已登录态与扩展配对尚未真机验收；继续按原方式使用，不写双轨。若后续验证通用底座能覆盖信息流、搜索、正文、评论、图片/截图与登录失效人工接续，再整体清退侧车、脚本与测试。
- **Lab Python**：`python_sandbox` / `run_lab_python` / `tinker_in_lab` 已移除；脚本走宿主 `run_command`，Lab 预览/小游戏保留。旧角色配置残留键会被忽略，不会重新注册入口。

## QQ 小号联调与验收

只使用已有、获准使用的 OneBot 本机协议服务。首次联调先用独立角色资料目录，不覆盖正式 Peter；两边都用测试账号。协议服务的 HTTP 和 WebSocket 必须可从 VEIL 所在电脑通过回环地址访问，并已开启令牌认证。在该角色的 `data/<role>/qq-account.json` 填写下例（账号、地址、端口和令牌都是占位，不提交此文件）：

```json
{
  "account": "10001",
  "owner": "10002",
  "http": "http://127.0.0.1:3100",
  "ws": "ws://127.0.0.1:3101",
  "http_token": "HTTP_ACCESS_TOKEN",
  "ws_token": "WS_ACCESS_TOKEN"
}
```

`account` 是 Peter 的小号，`owner` 是 Lan 发消息用的另一个号。端口和路径以现有服务为准；不要把令牌放到 URL。如两种协议使用同一令牌，两项填同一值。首次加文件或改绑定后重启该测试实例；在现有 MCP 服务列表打开 QQ。先核对连接和登录身份，再做 [实机验收](docs/ACCEPTANCE.md#qq--三端与自主社交)。最后关闭 QQ MCP，确认不再收取新事件、QQ 工具不再可用，桌面和手机仍可聊天。

[SnowLuma 好友申请接口](https://snowluma.github.io/zh/docs/api/request/set_friend_add_request) 公布的是既有服务的协议契约，不是这台电脑上的实测结论。它公开的好友请求示例是处理收到的申请；未找到可核实的主动发申请入口。先保留为未交付项，不用猜测接口或把「接受」标成「主动发起」。

QQ 适配逻辑集中在 `veil/integrations/qq_*.py`；主聊天通过既有 MCP 适配器注册取得投递入口。联调慢空间请求时开启 `veil.integrations.qq_protocol` 的 DEBUG 日志，逐操作查看耗时（不记录参数/私聊正文）；不要把增大超时算成提速。

### 关闭、解绑与删除 QQ

关闭当角色的 QQ MCP 只停 VEIL 的 QQ 收发，不退出 QQ，也不删除聊天或备份。想彻底解绑时，关掉该角色实例后移走该角色的 `qq-account.json`，并仅移除 `mcp-services.json` 中对应的内置 QQ 条目，保留其他服务。配置恢复时恢复同一份账号与开关，不能把它当另一个角色的绑定。回到还不认识 QQ 内置项的旧 VEIL 前，先从副本移除该 QQ 条目或恢复升级前 MCP 配置，避免旧版拒绝整份配置。

`qq-social.jsonl` 是 QQ 专属原文与回执；`qq-pending/` 是未完成回执的临时投影数据。确实要清除时，先核对未完成投递，再用备份留好要保留的部分；不是卸载 SnowLuma 的动作。QQ 主号的消息、图片和 Peter 已保存进 Brain 的经历是共用的聊天与记忆，关闭或解绑不会删掉它们；如果删掉 QQ 专属原文，写在 Brain 中的 QQ 引用就不再能回查。冷备也会保留绑定配置、开关和当时的数据，不会随解绑自动改写；如果凭据不再需要，另行轮换原协议令牌。不要为了清 QQ 扫整个共享媒体目录、聊天或 Brain。

## 历史交接

[2026-12-22 清理前交接与设计参考](https://github.com/yecays-ai/veil-agent/blob/e4399bd1cf455580291683d7b7da4450e1c5834c/HANDOFF.md) 保留原始调研和操作说明。
