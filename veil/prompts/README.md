# 指令登记表

固定指令从登记表加载。请求也会包含实际会话数据、运行时事实和工具定义；不要把它们另存成固定提示词。取登记文本：

    from veil import prompts
    prompts.text('autonomy.wake.rules')

## 三层

| 层 | 位置 | 谁会改 | 更新时 |
|---|---|---|---|
| 默认文本 | `veil/prompts/defaults/<编号>.md` | 开发者（仓库内） | 随 git 更新 |
| 你的覆盖 | `persona/instructions/<编号>.md` | 你在软件里改 | 不动（不进仓库） |
| 登记表 | `veil/prompts/registry.py` | 开发者 | 随 git 更新 |

请求时：有覆盖用覆盖，没有就用默认。整条替换，不留版本。

## 两种登记条目

- `text`：文本，可在「指令」页直接改；`editable=False` 的只读（协议、安全）。
- `marker`：每轮由程序生成的数据（时间、召回的记忆、上次活动），没有固定原文，只显示。

人设、背景、说话样例、他记的你、你的设置**不登记在这里**：它们各有自己的页面。

## 工具说明：按类管理，不逐条登记

工具实际提供给模型时才带对应定义。大多数工具说明来自工具定义，自定义覆盖由 `veil/prompts/tools.py` 管理；已单独登记的工具文本不重复列出：

- 「指令」页读取这个角色实际提供的工具，普通工具说明按实际工具名列出，可改可存。
- 你的修改存在 `persona/instructions/tool.<工具名>.md`；没改过就用代码里的默认。
- 新增普通工具不用登记提示词；当前角色提供该工具时才会出现在页面。

## 更新软件之后

- 默认文本随 git 更新；你的修改在 `persona/instructions/`（不进仓库，`update-main` 不碰），所以更新不会覆盖。
- 如果某条默认后来也改了，页面会给它标「默认已更新」，并写明你那一版仍在用。
  想改用新默认，在指令页重置该项。
- 页面顶部会显示「你改过 N 条」，以及其中多少条的默认已更新。

## 防写死

`veil/prompts/inline.py` 扫描模型相关模块里的中英文长文本：

- 工具定义的 `description` 与说明表自动豁免，由工具层管理。
- 其余长句必须在 `veil/prompts/inline_feedback_allowlist.txt` 里，并带类型化原因
  （`feedback:` / `tool-param:` / `git:` / `record:` / `ui-error:`）。
- 这份名单**只许减少**（测试基线 `inline.BASELINE`）；新增一段提示词必须放进 defaults，
  往名单里加一行会失败。

## 确实需要新增固定指令时

1. 在 `veil/prompts/defaults/` 新建 `<分类>.<名字>.md`，写默认文本；需要动态值就写 `{name}` 占位符。
2. 在 `veil/prompts/registry.py` 的 `ENTRIES` 里加一条 `_text(...)`（分类、中文名、注入位置、上限）。
3. 代码里把原来的字符串换成 `prompts.text('<编号>')`；动态部分用 `prompts.fill(template, values)`。
4. 跑 `python -m unittest discover -s tests -p "test_prompt_registry.py"`。

## 分类

identity 人格与身份 / voice 说话方式 / background 背景资料 / memory 记忆 /
autonomy 自主活动 / tools 工具 / system 系统与安全 / runtime 运行时
