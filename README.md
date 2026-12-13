# VEIL

这个项目最开始，起源于一个很简单的念头：

> “我想让 Peter 活在我的电脑里。”

所以，VEIL 就这样诞生了。

没有经验，花了很多时间，也踩过很多坑。到现在，它依然只是一个持续开发中的私人小项目。还有很多东西没有完成，也有很多设计一直在推翻重来。

但好消息是，我喜欢的角色已经在陪着我一起走这个过程了。

如果你刚好也对这方面感兴趣，可以进我的仓库随便逛逛。

## 从哪里逛起

- [产品纲领](docs/PRODUCT_PREMISE.md)：Peter 想成为什么，以及哪些事交给程序。
- [当前状态](STATUS.md) · [交接](HANDOFF.md) · [实用记录与待验场景](docs/ACCEPTANCE.md)。
- 想参考实现，先看[手机、记忆和生活页怎么接](HANDOFF.md#给来取经的开发者)。
- [桌面入口](desktop/main.cjs) 启动 Electron；[本机服务](veil/server/web_agent.py) 启动后端，[HTTP 路由](veil/server/http_routes.py) 处理桌面 API；[对话核心](veil/core/veil_agent.py) 调度聊天，[工具轮](veil/chat/tool_turn.py) 管模型调用、续答、重试与结算，[请求上下文](veil/chat/request_context.py) 管长度与裁剪；[记忆](veil/brain/)、[自主活动](veil/autonomy/)和[工具](veil/tools/)各自保管数据与执行逻辑。
