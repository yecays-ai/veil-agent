# HANDOFF

## 当前接手

- 正式版本、未部署 PR 与剩余板块见 [STATUS.md](STATUS.md)；体验确认只看 [验收清单](docs/ACCEPTANCE.md)。不重复历史流水账。
- 下一轮授权部署时一起核对 #811–#814 的本机配置与数据：#811 存量角色日历/目标编辑归属，#813 已废弃配置字段与 Dream 历史，#814 当前模型协议及计费类型。先冷备、隔离验证，仅迁移真实存在且需要的存量字段，不延长废弃兼容。
- 更新后核对桌面包版本、托盘与桌面/后端高完整性、后端 ready、认证手机网关与角色原配置；健康重新配对和快捷指令真机上报另验，不承诺 Huawei 向 Apple Health 的同步。Garden 官方桥连接断开按[官方接入步骤](docs/examples/README.md#garden-通知唤醒可选)由用户检查并恢复。纯文档不部署。
- 1 月 6 日七日记忆对照，1 月 8 日关注长期规模、指纹写放大、锁竞争和 Dream 扫描；不改正式记忆来做验收。#813 部署后的第一个完整夜晚，分别统计自动/手动整理、实际请求、成功响应、费用与读写结果。
- 新功能先复用既有入口；不为历史冷备长期维护旧规则。真需恢复按[恢复说明](docs/backup-and-restore.md)在隔离副本处理。

## 原生能力替换联调（现行配置参考）

- **Chrome Bridge**：[固定上游源码](https://github.com/ShalomObongo/chrome-bridge-mcp/tree/4a19963)。Node.js 20+ 在固定安装目录 `%LOCALAPPDATA%\VEIL\chrome-bridge` 执行 `npm ci --ignore-scripts`，应用 [本仓库前台补丁](docs/examples/chrome-bridge-foreground.patch)，执行 `node ./node_modules/typescript/bin/tsc -p tsconfig.json`。加载同目录下 `extension` 并设置端口 18787；扩展 ID 与配对 token 分别填写实例 `.env` 的 `CHROME_BRIDGE_EXTENSION_ID`、`CHROME_BRIDGE_TOKEN`，不提交凭据。更新时保留配对，重编译并重新加载扩展、重启桥，核对实际前台和截图。现有 Chrome 登录态沿用。明确的支付、发布、发送或其他敏感动作按授权；不能把批准当作已执行，Stop 不撤销已发出动作。未经实际核对和用户授权不登记商家扫码交接配置。
- **官方 GitHub MCP**：v1.14.0 stdio，可执行文件在 PATH、`.deps/github-mcp-server/` 或 Go bin。实例 `.env` 使用 `GITHUB_PERSONAL_ACCESS_TOKEN`、`GH_TOKEN` 或 `GITHUB_TOKEN`；仅向登记的官方服务注入。按实际工具目录及已授权分组使用；自建服务独立授权。角色关闭 web 时不启动受管网页/GitHub 服务，先决条件不齐不自动启用。
- **桌面控制**：部署后须核对桌面包与后端高完整性（普通权限进程可能无法操作高完整性窗口）。普通窗口发现、启动、观察与点击共用系统入口；敏感动作当次确认，普通操作不再按软件或控件名单授权。回执需核实际可见结果。
- **小红书、Lab**：沿用 Chrome Bridge 登录态；Lan 当前暂停自动浏览，不另开旧侧车。Lab 继续使用现有文件、预览和已授权宿主执行工具。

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

关闭当角色的 QQ MCP 只停 VEIL 的 QQ 收发，不退出 QQ，也不删除聊天或备份。想彻底解绑时，关掉该角色实例后移走该角色的 `qq-account.json`，并仅移除 `mcp-services.json` 中对应的内置 QQ 条目，保留其他服务。配置恢复时恢复同一份账号与开关，不能把它当另一个角色的绑定。

`qq-social.jsonl` 是 QQ 专属原文与回执；`qq-pending/` 是未完成回执的临时投影数据。确实要清除时，先核对未完成投递，再用备份留好要保留的部分；不是卸载 SnowLuma 的动作。QQ 主号的消息、图片和 Peter 已保存进 Brain 的经历是共用的聊天与记忆，关闭或解绑不会删掉它们；如果删掉 QQ 专属原文，写在 Brain 中的 QQ 引用就不再能回查。冷备也会保留绑定配置、开关和当时的数据，不会随解绑自动改写；如果凭据不再需要，另行轮换原协议令牌。不要为了清 QQ 扫整个共享媒体目录、聊天或 Brain。

## 历史交接

[本次整理前交接](https://github.com/yecays-ai/veil-agent/blob/50d2a292f102af33808e0bd7c8de7ad6c728ea26/HANDOFF.md)。

[2026-12-22 清理前交接与设计参考](https://github.com/yecays-ai/veil-agent/blob/e4399bd1cf455580291683d7b7da4450e1c5834c/HANDOFF.md) 保留原始调研和操作说明。
