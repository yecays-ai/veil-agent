# HANDOFF

## 原生能力替换联调（候选，未部署）

- **Chrome / Playwright MCP**：角色 `[web] enabled=true` 时自动注册并启用受管服务 `playwright`（`npx.cmd -y @playwright/mcp@0.0.88 --extension`）；MCP 总开关关闭或角色关闭 web 时不启动。Lan 需在正式 Chrome 从 Web Store 安装 Playwright Extension（id `mmlmfjhmonkocbjadbfplnigmagldckm`；Chrome 159 稳定版已不支持 `--load-extension` 临时加载）。首次浏览器工具调用（`.env` 尚无 token）会打开 connect 页，选已有标签并 Allow；MCP 退出/禁用只释放连接，不设置 `--close-tabs-on-disconnect`。授权标签归入名为 `VEIL` 的标签组；随后从扩展 UI（Manage clients / 设置）复制 `PLAYWRIGHT_MCP_EXTENSION_TOKEN` 写入实例 `.env`，下次 MCP 启动即带 token + `--resume-session --session-name VEIL`，自动恢复该空闲灰组而不必再次 Allow。**注意**：token 在首次配对前就配置时只会拿到新空白标签，起不到选已有标签的作用；首次配对后再填。官方文档要求扩展 >0.6.0；该 token+resume 路径本机未独立走通，首次真机请按 ACCEPTANCE 核对。如 Lan 不希望改标签组可在服务参数加 `--no-tab-group`（会改变重连/选已有标签行为，需重验）。`browser_take_screenshot` 的 PNG 以 ImageContent 回传，`_Worker` 已转为既有图片通道；审批策略按 DOM 结构判断链接/展开/表单/搜索/脚本/关闭等后果。
- **GitHub 官方 MCP**：保持 `github` 服务 id，使用官方 `github-mcp-server` 本地 stdio 与显式 `--tools` 的 26 个工具；安装到 `.deps/github-mcp-server/github-mcp-server.exe`、`gh` 的 Go bin 或 PATH，否则回退 `go run`。在实例 `.env` 写 `GITHUB_PERSONAL_ACCESS_TOKEN`（兼容 `GH_TOKEN` / `GITHUB_TOKEN`，只注入子进程，不写入 `mcp-services.json`）；旧的 `VEIL_GITHUB_READONLY_TOKEN` 不再读取。官方服务缺 token 会启动失败并报认证要求；未启 OAuth 免交互登录。旧配置里的 builtin `github` 行会被自动移除并以受管官方服务替代，全局 MCP 关开关保持原状。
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

P7 代码与架构收尾全部集中在 `#649`（`p7/final-closeout`，基于 `#648`）：全仓 15 个原巨型生产文件 + `model_settings.py` 已全部归位到既有模块并降到 1,200 行以下（≥1,200 行生产文件为 0），Brain 首页/列表/详情生命周期已拆开，请求组装改按候选能力取值，原生 Electron `smoke.cjs`、Node 90/90 与受影响 Python 单测通过。正式源码仍是 `#647`，本 PR 未部署。逐项状态和条件边界只看 [ACCEPTANCE.md](docs/ACCEPTANCE.md) 顶部。剩余仅条件删除正式库只读核查、部署与现场/P6 F 签收。

P7-03：实际存储入口看 BrainRead、brain_writer 和 brain_events；页面区间查询由 brain_growth 负责，Dream 通过 dream_profile 返回明确的写入结果。复验使用一份合成的旧库和冷备，核对原文换行、锁、版本、历史证据及删除恢复；保留历史反馈读取只供冷恢复，真实冷恢复不依赖已退役热备。正式库不直接试跑迁移，付费和 P6 F 另验。

P7-02：首轮已在两临时角色和本机离线模型 HTTP 端点抓包。复验时启用网页及本地 stdio，对比普通聊天和工作指令；旧状态只读事实，任务来源、服务与角色开关决定实际权限。保留默认受管命令与显式 detach；P6 F、正式设备与付费仍独立待验。

P7-01：计费与切换复测用隔离角色，按请求 ID 核对 reserve / dispatch / settle，不以总余额代替。后台请求使用选中线路的快照；候选切换后重新核对图片及参数，任务暂停与宿主权限不属于选线。见 docs/ACCEPTANCE.md。

P6 工具收口待复验：看实际请求而非注册总数；普通聊天和明确工作各一份，常驻通用入口 8–10，另列陪伴与按需。操作映射至原有路径、日志与断点语义，旧动作不是可调用工具。详见 docs/ACCEPTANCE.md。
- **P6 v7 宿主修复候选**：已修 Windows 正常退出会杀死明确保留的应用/服务（新增 `run_command.detach`；默认受管任务与超时/停止仍整树清理）；子 Agent 显式相对 `cwd` 按项目目录解析；`subagent`/`mcp_local` 的发现不再依赖配置里存在 `lab`，权限边界不变。已补本地回归，未做付费模型复验，F 仍未签收；未部署、未改正式 Peter 数据。

- **P6 v7 E 候选** 已用隔离 Chat.send、脚本化模型和真实 Windows 子进程跑通接入与调用。合入后由 F 用获准的真模型盲测一句目标，检查工具回执与重启后的调用。

- **P6 v7 D 已合入 #632**：新增并行子 Agent 能力（[subagents.py](veil/tools/subagents.py) + 在 Lab 分组按需展开的 `subagent` 工具），复用 A/B 的宿主命令、真实文件、联网/MCP、后台任务、单次完成通知与共享预算；旧只读 `delegate_agent.py`、`delegate` 工具与 `build` 分组已彻底删除（保留模型页可选 `delegate` 槽位，空值跟随聊天模型）。已在隔离数据 + 真实 `web_agent` HTTP + 真实 `deepseek-chat` 验证并行派单、中途闲聊、单停查资料、另一子 Agent 修复真实 Windows 项目并自动回传测试结果及权限不扩权。

## 当前接手

- QQ 候选以使用者获准使用的协议服务为边界。隔离跑测不使用正式 Peter、QQ 客户端注入或真实账号，不代表小号已接入。腾讯官方机器人使用另行注册的 AppID/AppSecret，不能替代 Peter 的个人小号。见 [官方接入说明](https://bot.q.qq.com/wiki/develop/api-v2/) 与 [验收边界](docs/ACCEPTANCE.md)。 如果要回到不认识 QQ 内置项的旧版，先备份新版配置、用升级前留下的 MCP 配置；不要在旧版打开的空设置页保存覆盖原文件。

- **从哪起步**：先看 [STATUS.md](STATUS.md) 的正式运行基线，再看 [ACCEPTANCE.md](docs/ACCEPTANCE.md) 的待验行为。主线、正式服务和真机体验分别记录。更新版本时，核对正式源码提交、服务重新启动和健康结果；只更新代码或 CI 通过，不记为正式已运行。
- **P6 平台 v7 · A → B → C1 → C2 → D 交接**：通用宿主命令与进程树原语在 [host_execution.py](veil/tools/host_execution.py)，真实路径文件与 `read_image` 视觉读图在 [host_files.py](veil/tools/host_files.py)，后台任务与完成通知在 [host_jobs.py](veil/tools/host_jobs.py)，并行子 Agent 在 [subagents.py](veil/tools/subagents.py)。旧工作台/Lab/maintenance（C1）、旧 `windows_files`/固定清单审批链（C2）和旧只读 `delegate`（D）均已清退；E 所需工具注册与热加载基础保持完整。
- **最近一次接力**：已读、个性化记忆及新记忆正文流程已进入正式运行基线。接下来随正常使用看 Peter 能否保留后来的理解、能否只更新有变化的记忆，以及 iPhone 和桌面上的前台已读表现。旧记忆没有在发布时被批量整理。
- **独立 UI 单**：[#612](https://github.com/yecays-ai/veil-agent/pull/612) 涉及一起的日子、收藏、聊天搜索、手机配色和语音倒数。小画框、手机首页重排和设置拆分均未纳入。
- **维护页**：发布和统计口径见 [维护说明](maintenance/README.md)；不从维护网页的更新时间推断 Peter 已更新。
- **日常维护再处理**：宽泛异常分支和过度防御、少数长函数（如 `windows_interaction._invoke`、`brain_health.run_health_scan`），以及按工单号累积的测试。架构增长检查继续沿用，不另开 G1 专项。

## 给来取经的开发者

- **一条聊天时间线，两套外壳。** [手机网关](veil/server/mobile_gateway.py)与[时间线](veil/server/chat_timeline.py)共用数据；[已读前端](desktop/chat-receipts.js)记录可见事实，不给模型猜用户有无看见。想复用，先看[手机通道测试](tests/test_mobile_lan.py)和[聊天回执测试](tests/test_web.py)。
- **记忆正文写理解，经历阶段留原证据。** 从[故事修订](veil/brain/event_story.py)和 [Dream 巩固](veil/brain/cognitive_consolidation.py)看如何保留事件和版本、选择不改正文，以及为什么不把原聊天重复塞给模型。复用前先看[实际验收边界](docs/ACCEPTANCE.md)。
- **同一份生活记录在两端复用。** [生活记录实现](veil/life/life_records.py)负责落盘；[生活页](desktop/chat-life.js)负责展现。便签回复和提醒用不同入口，不把留言变成推送。[生活记录回归](tests/test_life_records.py)适合作为最小接入检查。

## 历史交接

[上一版交接](https://github.com/yecays-ai/veil-agent/blob/34dd32cdc170209b5d611753cf93fc8a36a9af02/HANDOFF.md)保留此前移交与隔离验证记录。记忆设计见 [记忆专项总案](docs/phase4-memory-plan.md)，退役研究见[研究档案](https://github.com/yecays-ai/veil-agent/tree/399d8805d35d84128f95dbccc627654c92b916c8/research)。
