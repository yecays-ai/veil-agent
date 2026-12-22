# HANDOFF

## 当前接手

- 先查 [STATUS.md](STATUS.md) 的正式版本，再查 [验收清单](docs/ACCEPTANCE.md) 的已验范围和待验项。提交合入、正式进程运行、Lan 真机签收分别记；有新的验证，只更新对应条目，不在此叠写版本日志。
- **Brain / Dream**：12 月 29 日随正常使用回看正式记忆，核对召回是否拿到最新正文、证据是否可回查、Dream 有没有真实整理或正确跳过、故障和恢复是否可辨。不要为验收改写正式旧记忆。若需退回旧程序，用对应升级前完整冷备在隔离副本验证；不要拿升级后的正式库直接喂给旧代码。
- **真机**：用本人 iPhone 验输入/图文顺序、收到与重开后的表现、已读和心笺范围。Lan 已确认实体出纸及 QQ 基本功能，不重复要求签收；细分边界见验收清单。
- **工具与费用**：P6 的实机完整体验仍按 [验收清单](docs/ACCEPTANCE.md) 走；首轮/展开看实际工具定义，计费按同一请求的 reserve、dispatch、settle 核对，不看总余额猜。使用正式账号、付费模型或第三方写操作前，按各自授权范围执行。
- **部署交接**：更新前核对正式源码与目标主线、备份并验证，保留正式机器上已有的打印热修。更新后核对包与源码、后端及手机网关；只记录实测，不把 CI 当上线。
- **原生能力替换**：#684 未合并、未部署；联调方式见下节。

## 原生能力替换联调（候选，未部署）

- **Chrome / Playwright MCP**：角色 `[web] enabled=true` 时自动注册并启用受管服务 `playwright`（`npx.cmd -y @playwright/mcp@0.0.88 --extension`）；MCP 总开关关闭或角色关闭 web 时不启动。Lan 需在正式 Chrome 从 Web Store 安装 Playwright Extension（id `mmlmfjhmonkocbjadbfplnigmagldckm`；Chrome 159 稳定版已不支持 `--load-extension` 临时加载）。首次浏览器工具调用（`.env` 尚无 token）会打开 connect 页，选已有标签并 Allow；MCP 退出/禁用只释放连接，不设置 `--close-tabs-on-disconnect`。授权标签归入名为 `VEIL` 的标签组；随后从扩展 UI（Manage clients / 设置）复制 `PLAYWRIGHT_MCP_EXTENSION_TOKEN` 写入实例 `.env`，下次 MCP 启动即带 token + `--resume-session --session-name VEIL`，自动恢复该空闲灰组而不必再次 Allow。**注意**：token 在首次配对前就配置时只会拿到新空白标签，起不到选已有标签的作用；首次配对后再填。官方文档要求扩展 >0.6.0；该 token+resume 路径本机未独立走通，首次真机请按 ACCEPTANCE 核对。如 Lan 不希望改标签组可在服务参数加 `--no-tab-group`（会改变重连/选已有标签行为，需重验）。`browser_take_screenshot` 的 PNG 以 ImageContent 回传，`_Worker` 已转为既有图片通道；审批策略按 DOM 结构判断链接/展开/表单/搜索/脚本/关闭等后果。
- **GitHub 官方 MCP**：保持 `github` 服务 id，使用官方 GitHub MCP 本地 stdio 全目录（进入 GitHub 能力组按需加载）；安装到 `.deps/github-mcp-server/github-mcp-server.exe`、`gh` 的 Go bin 或 PATH，否则回退 `go run`。在实例 `.env` 写 `GITHUB_PERSONAL_ACCESS_TOKEN`（兼容 `GH_TOKEN` / `GITHUB_TOKEN`，只注入子进程，不写入 `mcp-services.json`）；旧的 `VEIL_GITHUB_READONLY_TOKEN` 不再读取。官方服务缺 token 会启动失败并报认证要求；未启 OAuth 免交互登录。旧配置里的 builtin `github` 行会被自动移除并以受管官方服务替代，全局 MCP 关开关保持原状。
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
