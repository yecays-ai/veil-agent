"""Per-action policy for the native MCP services: official GitHub and Playwright's user Chrome.

Read-only tools run directly. Writes ask before sending. Browser actions are classified from the
target element's structure (link, disclosure, form, search, script, upload, close) rather than
from button words or a site allowlist; anything unknown asks. External readOnlyHint annotations are
never the authority here.
"""
import json
import re
from urllib.parse import urlsplit

PLAYWRIGHT_SERVICE, GITHUB_SERVICE = 'playwright', 'github'
# Known reads in the official v1.14.0 catalog; this gates auto-approval, not visibility.
GITHUB_READ_TOOLS = frozenset((
    'actions_get', 'actions_list', 'custom_properties_read', 'get_code_quality_finding',
    'get_code_scanning_alert', 'get_commit', 'get_dependabot_alert', 'get_discussion',
    'get_discussion_comments', 'get_file_contents', 'get_gist', 'get_global_security_advisory',
    'get_job_logs', 'get_label', 'get_latest_release', 'get_me', 'get_notification_details',
    'get_release_by_tag', 'get_repository_tree', 'get_secret_scanning_alert', 'get_tag',
    'get_team_members', 'get_teams', 'issue_read', 'list_branches', 'list_code_scanning_alerts',
    'list_commits', 'list_dependabot_alerts', 'list_discussion_categories', 'list_discussions',
    'list_gists', 'list_global_security_advisories', 'list_issue_fields', 'list_issue_types',
    'list_issues', 'list_label', 'list_notifications', 'list_org_repository_security_advisories',
    'list_pull_requests', 'list_releases', 'list_repository_collaborators',
    'list_repository_security_advisories', 'list_secret_scanning_alerts', 'list_starred_repositories',
    'list_tags', 'projects_get', 'projects_list', 'pull_request_read', 'repository_ruleset_read',
    'search_code', 'search_commits', 'search_issues', 'search_orgs', 'search_pull_requests',
    'search_repositories', 'search_users', 'ui_get',
))
BROWSER_READ_TOOLS = frozenset((
    'browser_snapshot', 'browser_find', 'browser_console_messages', 'browser_network_requests',
    'browser_network_request', 'browser_take_screenshot', 'browser_wait_for', 'browser_hover',
    'browser_resize', 'browser_emulate_media', 'browser_navigate_back',
))
BROWSER_ASK_TOOLS = frozenset((
    'browser_evaluate', 'browser_run_code_unsafe', 'browser_file_upload', 'browser_drop',
    'browser_drag', 'browser_handle_dialog', 'browser_close',
))
BROWSER_INSPECT_TOOLS = frozenset((
    'browser_click', 'browser_type', 'browser_fill_form', 'browser_select_option', 'browser_press_key',
))
_BROWSER_ELEMENT_JS = (
    '(element) => {'
    'const tag = element.tagName.toLowerCase();'
    'const role = (element.getAttribute("role") || "").toLowerCase();'
    'const type = (element.getAttribute("type") || "").toLowerCase();'
    'const form = element.form || element.closest("form");'
    'const link = element.closest("a");'
    'const href = link ? link.getAttribute("href") : null;'
    'const submit = !!(form && form.querySelector("button:not([type]),button[type=submit],input[type=submit],input[type=image]"));'
    'const method = form ? (form.getAttribute("method") || "get").toLowerCase() : "";'
    'const values = form ? Array.from(form.querySelectorAll("input,textarea,select"))'
    ' .filter(x => !["password","hidden","submit","button","image","file"].includes((x.getAttribute("type") || "").toLowerCase()))'
    ' .slice(0, 8).map(x => ({name: x.name || x.getAttribute("aria-label") || x.id || x.tagName.toLowerCase(),'
    ' value: String(["checkbox","radio"].includes((x.type || "").toLowerCase()) ? (x.checked ? "checked" : "unchecked") : (x.value || "")).slice(0, 120)})) : [];'
    'return {url: element.ownerDocument.location.href, title: element.ownerDocument.title,'
    ' tag, role, type, href: href ? String(href).slice(0, 500) : null,'
    ' onclick: !!(element.hasAttribute("onclick") || (link && link.hasAttribute("onclick"))),'
    ' summary: !!element.closest("summary"),'
    ' ariaExpanded: element.hasAttribute("aria-expanded"),'
    ' ariaControls: element.hasAttribute("aria-controls"), formSubmit: submit,'
    ' formValues: values,'
    ' search: type === "search" || role === "searchbox" || !!element.closest("[role=search]")'
    '  || (!!form && method === "get" && (tag === "input" || tag === "textarea")),'
    ' contentEditable: !!element.isContentEditable, disabled: !!element.disabled};'
    '}'
)
_BROWSER_PAGE_JS = '() => ({url: location.href, title: document.title})'
_BROWSER_ACTIVE_JS = (
    '() => {const e = document.activeElement;'
    'const type = e ? (e.getAttribute("type") || "").toLowerCase() : "";'
    'const role = e ? (e.getAttribute("role") || "").toLowerCase() : "";'
    'return {url: location.href, title: document.title, tag: e ? e.tagName.toLowerCase() : "", type, role,'
    ' search: type === "search" || role === "searchbox" || !!(e && e.closest("[role=search]")),'
    ' summary: !!(e && e.closest("summary"))};}'
)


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


def page(worker):
    if worker is None:
        return {}
    try:
        data = parse_json_result(worker.call('browser_evaluate', {'function': _BROWSER_PAGE_JS, 'format': 'json'}))
    except Exception:
        data = None
    return {'url': str((data or {}).get('url') or '')[:240],
            'title': str((data or {}).get('title') or '')[:120]} if data else {}


def inspect(worker, tool, args):
    targets = []
    if tool == 'browser_fill_form':
        targets = [field.get('target') for field in (args.get('fields') or [])
                   if isinstance(field, dict) and isinstance(field.get('target'), str)]
    elif tool in ('browser_click', 'browser_type', 'browser_select_option') and isinstance(args.get('target'), str):
        targets = [args['target']]
    info = {'url': '', 'title': '', 'fields': [], 'error': False}
    if tool == 'browser_press_key':
        try:
            data = parse_json_result(worker.call('browser_evaluate', {'function': _BROWSER_ACTIVE_JS, 'format': 'json'}))
        except Exception:
            data = None
        if data:
            info.update(url=str(data.get('url') or '')[:240], title=str(data.get('title') or '')[:120])
            info['fields'].append(data)
        else:
            info['error'] = True
        return info
    for target in targets:
        try:
            data = parse_json_result(worker.call('browser_evaluate', {
                'target': target, 'function': _BROWSER_ELEMENT_JS, 'format': 'json'}))
        except Exception:
            data = None
        if data:
            info['url'] = info['url'] or str(data.get('url') or '')[:240]
            info['title'] = info['title'] or str(data.get('title') or '')[:120]
            info['fields'].append(data)
        else:
            info['error'] = True
    if not targets:
        info['error'] = True
    if info['error'] and not info['url']:
        info.update(page(worker))
    return info


def action_decision(tool, args, info):
    if info.get('error') or (not info.get('fields') and tool in BROWSER_INSPECT_TOOLS):
        return 'ask'
    fields = info.get('fields') or []
    if tool == 'browser_click':
        field = fields[0] if fields else {}
        href = str(field.get('href') or '')
        if (href and href not in ('#',) and not href.lower().startswith('javascript:')
                and not field.get('onclick')):
            return 'allow'
        if (field.get('tag') == 'summary' or field.get('summary') or field.get('ariaExpanded')
                or field.get('ariaControls') or field.get('role') in ('tab', 'treeitem', 'link')):
            return 'allow'
        return 'ask'
    if tool in ('browser_type', 'browser_fill_form'):
        return 'ask'
    if tool == 'browser_select_option':
        return 'allow' if all(f.get('search') for f in fields) else 'ask'
    if tool == 'browser_press_key':
        key = str(args.get('key') or '')
        if key.split('+')[-1] in ('Enter', 'Return', 'Space', ' '):
            field = fields[0] if fields else {}
            if field.get('search') or (field.get('tag') in ('body', 'html', '') and '+' not in key):
                return 'allow'
            return 'ask'
        return 'allow' if key in ('Tab', 'Shift+Tab', 'Escape', 'PageDown', 'PageUp', 'Home', 'End',
                                  'ArrowDown', 'ArrowUp', 'ArrowLeft', 'ArrowRight') else 'ask'
    return 'ask'


def tool_policy(sid, tool, args=None, *, worker=None):
    """Return (decision, page_info) for a native MCP tool, or None for other services."""
    if sid == GITHUB_SERVICE:
        return ('allow' if tool in GITHUB_READ_TOOLS else 'ask'), {}
    if sid != PLAYWRIGHT_SERVICE:
        return None
    if tool == 'browser_tabs':
        if args is None:
            return 'ask', {}
        action = args.get('action')
        if action == 'close':
            return 'ask', {}
        url = str(args.get('url') or '')
        if action == 'new' and url and urlsplit(url).scheme.lower() not in ('http', 'https'):
            return 'ask', {'url': url}
        return 'allow', {}
    if tool == 'browser_navigate':
        if args is None:
            return 'ask', {}
        url = str(args.get('url') or '')
        if urlsplit(url).scheme.lower() not in ('http', 'https'):
            return 'ask', {'url': url}
        return 'allow', {}
    if tool in BROWSER_READ_TOOLS:
        return 'allow', {}
    if tool in BROWSER_ASK_TOOLS:
        return 'ask', (page(worker) if worker is not None else {})
    if tool in BROWSER_INSPECT_TOOLS:
        if args is None:
            return 'ask', {}
        info = inspect(worker, tool, args) if worker is not None else {}
        return action_decision(tool, args, info), info
    return 'ask', {}


def readable(sid, tool):
    if sid == GITHUB_SERVICE:
        return tool in GITHUB_READ_TOOLS
    if sid == PLAYWRIGHT_SERVICE:
        return tool in BROWSER_READ_TOOLS
    return False


def needs_checkpoint(sid, tool, args=None):
    if sid == GITHUB_SERVICE:
        return tool not in GITHUB_READ_TOOLS
    if sid == PLAYWRIGHT_SERVICE:
        if tool in BROWSER_READ_TOOLS:
            return False
        if tool == 'browser_tabs':
            return isinstance(args, dict) and args.get('action') == 'close'
        if tool == 'browser_navigate':
            return urlsplit(str((args or {}).get('url') or '')).scheme.lower() not in ('http', 'https')
        return True
    return None


def browser_action_text(tool, args, info):
    target = str(args.get('element') or args.get('target') or '')
    if tool == 'browser_click':
        field = (info.get('fields') or [{}])[0]
        action = '点击 ' + (target or '页面元素')
        if field.get('formSubmit') or field.get('tag') == 'button':
            action += '（可能提交表单或触发页面写入）'
        values = field.get('formValues') or []
        if field.get('formSubmit') and values:
            action += '；表单当前内容：' + '，'.join(
                f'{v.get("name")}={shown(v.get("value") or "", 120)}' for v in values[:6])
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
        return f'标签页操作：close {args.get("index", "当前标签")}'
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
    return tool + ' ' + shown(json.dumps(args, ensure_ascii=False), 220)


def approval_prompt(sid, tool, args, info, *, who, login=''):
    if sid == GITHUB_SERVICE:
        repo = ''
        if isinstance(args, dict) and (args.get('owner') or args.get('repo')):
            repo = '/'.join(str(v) for v in (args.get('owner'), args.get('repo')) if v)
        detail = ''
        if isinstance(args, dict):
            rest = {k: v for k, v in args.items() if k not in ('owner', 'repo')}
            if rest:
                detail = shown(json.dumps(rest, ensure_ascii=False), 360)
        lines = [f'{who} 想通过 GitHub 官方 MCP 执行远端操作。',
                 '站点/账号：github.com' + (f'（{login}）' if login else '（本机已授权的 GitHub 身份）'),
                 f'仓库：{repo or "未指定（按工具参数）"}',
                 f'动作：{tool}']
        if detail:
            lines.append('内容：' + detail)
        lines.append('只批准这一次实际操作；取消或 Stop 不会发出。同意吗？y/N ')
        return '\n'.join(lines)
    page_info = (info or {}).get('url') or '当前浏览器页面'
    title = (info or {}).get('title') or ''
    lines = [f'{who} 想在浏览器里执行操作。',
             f'站点/页面：{page_info[:200]}' + (f'（{title[:60]}）' if title else ''),
             f'动作：{browser_action_text(tool, args or {}, info or {})}',
             '只批准这一次实际操作；取消或 Stop 不会发出。同意吗？y/N ']
    return '\n'.join(lines)
