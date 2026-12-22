"""One approval policy for managed GitHub and Chrome Bridge MCP tools."""
import json
from urllib.parse import urlsplit

from veil.integrations.mcp_local import CHROME_BRIDGE_SERVICE

GITHUB_SERVICE = 'github'
BROWSER_READ_TOOLS = frozenset(('browser_tabs', 'browser_snapshot', 'browser_text',
                               'browser_screenshot', 'browser_console'))
BROWSER_DIRECT_TOOLS = BROWSER_READ_TOOLS | {'browser_attach', 'browser_detach', 'browser_hover', 'browser_scroll'}
_PAGE_JS = '({url: location.href, title: document.title})'
_ELEMENT_JS = """
(ref) => {
    const el = ref === null ? document.activeElement : window.__cbref?.map?.get(ref);
    if (!el?.isConnected) return {url: location.href, title: document.title};
    const tag = el.localName;
    const role = el.getAttribute("role");
    const link = el.closest("a");
    const control = el.closest("button,input");
    return {url: location.href, title: document.title, tag, role,
        label: ref === null ? null : (el.getAttribute("aria-label") || el.textContent || "").trim().slice(0, 100),
        href: link?.getAttribute("href"),
        onclick: el.hasAttribute("onclick") || link?.hasAttribute("onclick"),
        summary: !!el.closest("summary"), expanded: el.hasAttribute("aria-expanded"),
        submit: !!(control?.form && ["submit", "image"].includes(control.type)),
        search: el.type === "search" || role === "searchbox" || !!el.closest("[role=search]")};
}
"""
VIDEO_STATUS_EXPRESSIONS = frozenset(
    f'document.querySelector("{selector}")?.{field}'
    for selector in ('video', 'audio')
    for field in ('paused', 'ended', 'currentTime', 'duration', 'readyState')
)


def shown(text, limit):
    text = str(text)
    return text if len(text) <= limit else f'{text[:limit]}…（共 {len(text)} 字符，以下仅显示前面部分）'


def parse_json_result(text):
    if not isinstance(text, str):
        return None
    try:
        data, _ = json.JSONDecoder().raw_decode(text.lstrip())
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _evaluate(worker, expression):
    if worker is not None:
        try:
            return parse_json_result(worker.call('browser_evaluate', {'expression': expression})) or {}
        except Exception:
            pass
    return {}


def _web_url(url, *, relative=False):
    try:
        return urlsplit(url).scheme.lower() in (('http', 'https', '') if relative else ('http', 'https'))
    except ValueError:
        return False


def action_decision(tool, args, info):
    tag = info.get('tag')
    if tool == 'browser_click' and tag:
        if info.get('submit') or info.get('onclick') or args.get('doubleClick') or args.get('button', 'left') != 'left':
            return 'ask'
        href = str(info.get('href') or '').strip()
        if href and href != '#':
            safe = _web_url(href, relative=True)
        else:
            safe = info.get('summary') or info.get('expanded') or info.get('role') in ('tab', 'treeitem')
    elif tool == 'browser_select_option':
        safe = tag == 'select' and info.get('search')
    elif tool == 'browser_press_key':
        key, modifiers = args.get('key'), args.get('modifiers') or []
        safe = (key == 'Tab' and modifiers in ([], ['Shift'])) or (not modifiers and (
            key in ('Escape', 'PageDown', 'PageUp', 'Home', 'End', 'ArrowDown', 'ArrowUp', 'ArrowLeft', 'ArrowRight')
            or (key in ('Enter', 'Space', ' ') and (info.get('search') or tag in ('body', 'html')))))
    else:
        safe = False
    return 'allow' if safe else 'ask'


def tool_policy(sid, tool, args=None, *, worker=None, read_hint=False):
    """Return (decision, page_info) for managed services, or None for others."""
    if sid == GITHUB_SERVICE:
        return ('allow' if read_hint else 'ask'), {}
    if sid != CHROME_BRIDGE_SERVICE:
        return None
    if tool in BROWSER_DIRECT_TOOLS:
        return 'allow', {}
    if args is None:
        return 'ask', {}
    if tool in ('browser_new_tab', 'browser_navigate'):
        action, url = args.get('action', 'goto'), str(args.get('url') or '')
        safe = _web_url(url) or url == 'about:blank'
        if tool == 'browser_navigate':
            safe = (action == 'goto' and safe) or action in ('back', 'forward', 'reload')
        return ('allow' if safe else 'ask'), {'url': url} if url else {}
    if tool == 'browser_wait_for' and not args.get('expression'):
        return 'allow', {}
    if tool in ('browser_evaluate', 'browser_wait_for') and str(args.get('expression') or '') in VIDEO_STATUS_EXPRESSIONS:
        return 'allow', {}
    if tool in ('browser_click', 'browser_select_option', 'browser_press_key'):
        ref = args.get('ref') if tool != 'browser_press_key' else None
        if isinstance(ref, str) or tool == 'browser_press_key':
            info = _evaluate(worker, f'({_ELEMENT_JS})({json.dumps(ref)})')
            return action_decision(tool, args, info), info
    return 'ask', _evaluate(worker, _PAGE_JS)


def readable(sid, tool, read_hint=False):
    return read_hint if sid == GITHUB_SERVICE else sid == CHROME_BRIDGE_SERVICE and tool in BROWSER_READ_TOOLS


def needs_checkpoint(sid, tool, args=None, read_hint=False):
    policy = tool_policy(sid, tool, args, read_hint=read_hint)
    return policy[0] != 'allow' if policy else None


def browser_action_text(tool, args, info):
    target = info.get('label') or args.get('ref') or '当前焦点'
    if tool == 'browser_click':
        target = f'坐标 ({args["x"]}, {args["y"]})' if not args.get('ref') and 'x' in args and 'y' in args else target
        return f'点击 {target}（可能触发页面操作）'
    if tool == 'browser_type':
        return f'在 {target} 输入：{shown(args.get("text") or "", 300)}' + ('（并提交）' if args.get('submit') else '')
    if tool == 'browser_select_option':
        return f'在 {target} 选择：{args.get("values")}'
    if tool == 'browser_press_key':
        return '按键：' + '+'.join([*(args.get('modifiers') or []), str(args.get('key') or '')])
    if tool in ('browser_navigate', 'browser_new_tab'):
        return f'打开／导航到：{shown(args.get("url") or args.get("action") or "", 200)}'
    if tool in ('browser_evaluate', 'browser_wait_for'):
        return '执行页面脚本（能读写页面或发请求）：' + shown(args.get('expression') or '', 400)
    if tool == 'browser_cdp':
        return f'运行 Chrome 调试命令（可访问登录态或更改浏览器）：{args.get("method")} ' + shown(json.dumps(args.get('params') or {}, ensure_ascii=False), 220)
    if tool == 'browser_upload':
        return f'上传文件到 {target}：{args.get("files")}'
    if tool == 'browser_handle_dialog':
        return f'处理页面对话框：accept={args.get("accept", True)} {args.get("promptText") or ""}'
    if tool == 'browser_close_tab':
        return f'关闭 Chrome 标签：{args.get("tabId", "当前受控标签")}'
    return tool + ' ' + shown(json.dumps(args, ensure_ascii=False), 220)


def approval_prompt(sid, tool, args, info, *, who, login=''):
    args, info = args or {}, info or {}
    if sid == GITHUB_SERVICE:
        repo = '/'.join(str(args[k]) for k in ('owner', 'repo') if args.get(k))
        detail = {k: v for k, v in args.items() if k not in ('owner', 'repo')}
        account = login or '本机已授权的 GitHub 身份'
        lines = [f'{who} 想通过 GitHub 官方 MCP 执行远端操作。',
                 f'站点/账号：github.com（{account}）',
                 f'仓库：{repo or "未指定（按工具参数）"}',
                 f'动作：{tool}']
        if detail:
            lines.append('内容：' + shown(json.dumps(detail, ensure_ascii=False), 360))
    else:
        url = str(info.get('url') or '当前浏览器页面')[:200]
        title = str(info.get('title') or '')[:60]
        lines = [f'{who} 想在浏览器里执行操作。',
                 f'站点/页面：{url}' + (f'（{title}）' if title else ''),
                 f'动作：{browser_action_text(tool, args, info)}']
    return '\n'.join([*lines, '只批准这一次实际操作；取消或 Stop 不会发出。同意吗？y/N '])
