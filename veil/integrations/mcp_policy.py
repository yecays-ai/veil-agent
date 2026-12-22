"""Per-action policy for the native MCP services: official GitHub and Playwright's user Chrome.

Read-only tools run directly. Writes ask before sending. Browser actions are classified from the
target element's structure (link, disclosure, form, search, script, upload, close) rather than
from button words or a site allowlist; anything unknown asks. GitHub read hints are
provided by the caller only for the trusted official server.
"""
import json
import re
from urllib.parse import urlsplit

PLAYWRIGHT_SERVICE, GITHUB_SERVICE = 'playwright', 'github'
BROWSER_READ_TOOLS = frozenset((
    'browser_snapshot', 'browser_find', 'browser_console_messages', 'browser_network_requests',
    'browser_network_request', 'browser_take_screenshot', 'browser_wait_for', 'browser_hover',
    'browser_resize', 'browser_emulate_media', 'browser_navigate_back',
    'browser_mouse_move_xy', 'browser_mouse_wheel', 'browser_generate_locator',
    'browser_route_list', 'browser_verify_element_visible', 'browser_verify_list_visible',
    'browser_verify_text_visible', 'browser_verify_value',
))
BROWSER_INSPECT_TOOLS = frozenset((
    'browser_click', 'browser_select_option', 'browser_press_key',
))
_PAGE_JS = '() => ({url: location.href, title: document.title})'
_ELEMENT_JS = """
(target) => {
    const element = target || document.activeElement;
    const tag = element?.tagName.toLowerCase();
    const role = element?.getAttribute("role")?.toLowerCase();
    const type = element?.getAttribute("type")?.toLowerCase();
    const link = element?.closest("a");
    const form = element?.form || element?.closest("form");
    const control = element?.closest("button,input");
    const doc = element?.ownerDocument || document;
    return {url: doc.location.href, title: doc.title, tag, role,
        href: link?.getAttribute("href")?.slice(0, 500),
        onclick: element?.hasAttribute("onclick") || link?.hasAttribute("onclick"),
        summary: !!element?.closest("summary"), ariaExpanded: element?.hasAttribute("aria-expanded"),
        formSubmit: !!(control?.form && ["submit", "image"].includes(control.type)),
        search: type === "search" || role === "searchbox" || !!element?.closest("[role=search]")
            || (!!target && form?.method === "get" && (tag === "input" || tag === "textarea"))};
}
"""


def shown(text, limit):
    text = str(text)
    return text if len(text) <= limit else f'{text[:limit]}…（共 {len(text)} 字符，以下仅显示前面部分）'


def parse_json_result(text):
    if not isinstance(text, str):
        return None
    match = re.search(r'### Result\s*\n(.*?)(?:\n### |\Z)', text, re.S)
    candidate = (match.group(1) if match else text).strip()
    try:
        data = json.loads(candidate)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _evaluate(worker, function, **params):
    if worker is not None:
        try:
            return parse_json_result(worker.call('browser_evaluate', {**params, 'function': function, 'format': 'json'})) or {}
        except Exception:
            pass
    return {}


def page(worker):
    return _evaluate(worker, _PAGE_JS)


def inspect(worker, tool, args):
    target = args.get('target')
    field = (_evaluate(worker, _ELEMENT_JS) if tool == 'browser_press_key' else
             _evaluate(worker, _ELEMENT_JS, target=target) if isinstance(target, str) else {})
    return {**(field or page(worker)), 'fields': [field] if field else []}


def _web_url(url, *, relative=False):
    try:
        return urlsplit(url).scheme.lower() in (('http', 'https', '') if relative else ('http', 'https'))
    except ValueError:
        return False


def action_decision(tool, args, info):
    fields = info.get('fields') or []
    if info.get('error') or not fields:
        return 'ask'
    field = fields[0]
    if tool == 'browser_click':
        if field.get('formSubmit') or field.get('onclick'):
            return 'ask'
        href = str(field.get('href') or '').strip()
        if href and href != '#':
            return 'allow' if _web_url(href, relative=True) else 'ask'
        safe = (field.get('tag') == 'summary' or field.get('summary') or field.get('ariaExpanded')
                or field.get('role') in ('tab', 'treeitem'))
    elif tool == 'browser_select_option':
        safe = field.get('search')
    elif tool == 'browser_press_key':
        key = str(args.get('key') or '')
        if key.split('+')[-1] in ('Enter', 'Return', 'Space', ' '):
            safe = field.get('search') or (field.get('tag') in ('body', 'html', '') and '+' not in key)
        else:
            safe = key in ('Tab', 'Shift+Tab', 'Escape', 'PageDown', 'PageUp', 'Home', 'End',
                           'ArrowDown', 'ArrowUp', 'ArrowLeft', 'ArrowRight')
    else:
        safe = False
    return 'allow' if safe else 'ask'


def tool_policy(sid, tool, args=None, *, worker=None, read_hint=False):
    """Return (decision, page_info) for a native MCP tool, or None for other services."""
    if sid == GITHUB_SERVICE:
        return ('allow' if read_hint else 'ask'), {}
    if sid != PLAYWRIGHT_SERVICE:
        return None
    if tool in BROWSER_READ_TOOLS:
        return 'allow', {}
    if args is None:
        return 'ask', {}
    if tool in ('browser_tabs', 'browser_navigate'):
        action, url = args.get('action'), str(args.get('url') or '')
        if tool == 'browser_tabs':
            if action in ('list', 'select') or (action == 'new' and not url):
                return 'allow', {}
            if action != 'new':
                return 'ask', {}
        return ('allow', {}) if _web_url(url) else ('ask', {'url': url})
    if tool in BROWSER_INSPECT_TOOLS:
        info = inspect(worker, tool, args)
        return action_decision(tool, args, info), info
    return 'ask', page(worker)


def readable(sid, tool, read_hint=False):
    return read_hint if sid == GITHUB_SERVICE else sid == PLAYWRIGHT_SERVICE and tool in BROWSER_READ_TOOLS


def needs_checkpoint(sid, tool, args=None, read_hint=False):
    policy = tool_policy(sid, tool, args, read_hint=read_hint)
    return policy[0] != 'allow' if policy else None


def browser_action_text(tool, args, info):
    target = str(args.get('element') or args.get('target') or '')
    if tool == 'browser_click':
        field = (info.get('fields') or [{}])[0]
        action = '点击 ' + (target or '页面元素')
        if field.get('formSubmit') or field.get('tag') == 'button':
            action += '（可能提交表单或触发页面写入）'
        return action
    if tool == 'browser_type':
        return f'在 {target or "输入框"} 输入：{shown(args.get("text") or "", 300)}' + ('（并提交）' if args.get('submit') else '')
    if tool == 'browser_fill_form':
        fields = [f'{row.get("name") or row.get("target")}={shown(row.get("value") or "", 120)}'
                  for row in args.get('fields') or [] if isinstance(row, dict)]
        return '填写表单字段：' + '；'.join(fields)
    if tool == 'browser_select_option':
        return f'在 {target or "下拉框"} 选择：{args.get("values")}'
    if tool == 'browser_press_key':
        return f'按键：{args.get("key")}'
    if tool == 'browser_tabs':
        return f'标签页操作：{args.get("action")} {args.get("url") or args.get("index", "当前标签")}'
    if tool == 'browser_navigate':
        return f'导航到：{shown(args.get("url") or "", 200)}'
    if tool == 'browser_evaluate':
        return '执行页面脚本（可读写页面、发请求，不只是查看）：' + shown(args.get('function') or '', 400)
    if tool == 'browser_run_code_unsafe':
        return '执行 Playwright 代码（任意浏览器/本机脚本能力）：' + shown(args.get('code') or '', 400)
    if tool == 'browser_file_upload':
        return f'上传文件：{args.get("paths")}'
    if tool == 'browser_drop':
        return f'拖放内容到 {target or "页面元素"}：{args.get("paths") or args.get("data")}'
    if tool == 'browser_drag':
        return f'拖动 {args.get("startTarget")} 到 {args.get("endTarget")}'
    if tool == 'browser_handle_dialog':
        return f'处理页面对话框：accept={args.get("accept")} {args.get("promptText") or ""}'
    if tool == 'browser_close':
        return '关闭当前受控浏览器会话与其中的标签页（扩展模式下的关闭行为尚未在正式 Chrome 真机验证）'
    if tool.startswith(('browser_cookie_', 'browser_localstorage_', 'browser_sessionstorage_')) or tool in ('browser_storage_state', 'browser_set_storage_state'):
        return f'访问或更改浏览器登录态／站点存储：{tool}'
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
