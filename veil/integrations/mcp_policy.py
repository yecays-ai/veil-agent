"""One approval policy for managed GitHub and Chrome Bridge MCP tools."""
import json
import re
from urllib.parse import parse_qsl, unquote, urlsplit

from veil.integrations.mcp_local import CHROME_BRIDGE_SERVICE

GITHUB_SERVICE = 'github'
CHROME_NOT_CONNECTED = (
    'Chrome Bridge 未连接。若已配对且 Chrome 已关闭，打开 desktop_control，'
    '用应用发现找到 Chrome，将返回的 app_id 交给 windows_launch，'
    '然后重试 browser_new_tab；首次需加载并配对扩展。'
)
_CONFIRM_LABEL = re.compile(
    r'^(?:(?:confirm|ok|apply|continue|done|next)\b|\u786e\u5b9a|\u786e\u8ba4|\u5e94\u7528|\u7ee7\u7eed|\u5b8c\u6210)',
    re.IGNORECASE,
)
# Reviewed native reads in github-mcp-server v1.14.0. New or unannotated tools ask.
GITHUB_READ_TOOLS = frozenset('''
actions_get actions_list custom_properties_read get_code_quality_finding get_code_scanning_alert get_commit
get_dependabot_alert get_discussion get_discussion_comments get_file_contents get_gist get_global_security_advisory
get_job_logs get_label get_latest_release get_me get_notification_details get_release_by_tag get_repository_tree
get_secret_scanning_alert get_tag get_team_members get_teams issue_read list_branches list_code_scanning_alerts
list_commits list_dependabot_alerts list_discussion_categories list_discussions list_gists list_global_security_advisories
list_issue_fields list_issue_types list_issues list_label list_notifications list_org_repository_security_advisories
list_pull_requests list_releases list_repository_collaborators list_repository_security_advisories
list_secret_scanning_alerts list_starred_repositories list_tags projects_get projects_list pull_request_read
repository_ruleset_read search_code search_commits search_issues search_orgs search_pull_requests search_repositories
search_users ui_get
'''.split())
BROWSER_READ_TOOLS = frozenset(('browser_tabs', 'browser_snapshot', 'browser_text',
                               'browser_screenshot', 'browser_console'))
BROWSER_DIRECT_TOOLS = BROWSER_READ_TOOLS | {'browser_attach', 'browser_detach', 'browser_hover', 'browser_scroll'}
_PAGE_JS = '({url: location.href, title: document.title, document: performance.timeOrigin, epoch: window.__cbref?.epoch || null})'
_ELEMENT_JS = r"""
(target) => {
    const el = target.ref ? window.__cbref?.map?.get(target.ref) :
        Number.isFinite(target.x) && Number.isFinite(target.y) ? document.elementFromPoint(target.x, target.y) :
        document.activeElement;
    if (!el?.isConnected) return {url: location.href, title: document.title, document: performance.timeOrigin, epoch: window.__cbref?.epoch || null};
    const tag = el.localName;
    const role = el.getAttribute("role");
    const link = el.closest("a");
    const control = el.closest('button,input,select,[role=button],[role=radio],[role=option]') || el;
    const label = (control.getAttribute("aria-label") || control.innerText || control.title || "").trim().slice(0, 100);
    const form = control.form || control.closest("form");
    const fieldKeys = e => [e.name, e.id, e.getAttribute('aria-label'), e.placeholder, ...Array.from(e.labels || [], l => l.innerText)].filter(Boolean);
    const protectedField = (e, keys) => e.type === 'password' || /passw|secret|token|cookie|auth|api.?key|credential|user.?name|verification|one.time|card|cc-|otp|\bpin\b|密码|密钥|验证码|卡号/i.test([...keys, e.autocomplete].join(' '));
    const sensitive = protectedField(control, fieldKeys(control));
    const field = ['text', 'search'].includes(control.type) && control.localName === 'input' && !sensitive;
    const searchName = /search|\u641c\u7d22|\u67e5\u627e/i;
    const searchForm = form?.method === 'get' && searchName.test(new URL(form.action).pathname);
    const search = (field && (!form || form.method === 'get') && (control.type === 'search' || role === 'searchbox' || searchForm ||
        (!form && searchName.test([control.id, control.name, control.getAttribute('aria-label'), control.placeholder].join(' '))))) ||
        ((searchForm || el.closest('[role=search]')) && /^(search|\u641c\u7d22|\u67e5\u627e)$/i.test(label));
    const cart = /^(add to (cart|basket|bag)|\u52a0\u5165\u8d2d\u7269\u8f66|\u52a0\u8d2d\u7269\u8f66|\u52a0\u8d2d|\u52a0\u5165\u8d2d\u7269\u888b)$/i.test(label);
    const optionLabel = /^(size|colour|color|quantity|variant|style|\u989c\u8272(?:\u5206\u7c7b)?|\u5c3a\u7801|\u5c3a\u5bf8|\u89c4\u683c|\u6b3e\u5f0f|\u6570\u91cf)[:\uff1a]?$/i;
    let variant = false;
    const commit = /buy now|checkout|\bpurchase\b|place order|pay|submit|publish|send|sign out|log out|delete|unsubscribe|\u8d2d\u4e70|\u4e0b\u5355|\u4ed8\u6b3e|\u652f\u4ed8|\u63d0\u4ea4|\u53d1\u5e03|\u53d1\u9001/i.test(label);
    const submission = {};
    if (target.activate && !search && !cart && control.matches('button,input[type=submit],input[type=image],[role=button]')) {
        const composer = form || control.closest('dialog,[role=dialog],[role=form]');
        const payment = /buy now|checkout|\bpurchase\b|place order|pay|购买|付款|支付|结账|下单/i.test(label);
        if (!payment && ((form && ['submit', 'image'].includes(control.type)) ||
                /^(?:post|publish|reply|send|submit)(?:\s|$)|^(?:发布|发表|回复|发送|提交)/i.test(label))) {
            submission.draft = [];
            const fields = form ? [...form.elements] : [...(composer?.querySelectorAll('input,textarea') || [])];
            for (const e of [...fields, ...(composer?.querySelectorAll('[contenteditable=true],[contenteditable=plaintext-only]') || [])]) {
                if (!e.isContentEditable && !e.matches('textarea,input:not([type]),input[type=text],input[type=email]')) continue;
                if (!e.checkVisibility({visibilityProperty:true, opacityProperty:true}) || e.matches(':disabled,[aria-readonly=true]') || e.readOnly ||
                    (form && e.form && e.form !== form) || e.closest('[inert],[aria-hidden=true]')) continue;
                const keys = fieldKeys(e);
                if (protectedField(e, keys)) continue;
                const field = [['收件人', /^(?:to|recipient|收件人)$/i], ['主题', /^(?:subject|title|标题|主题)$/i],
                    ['正文', /^(?:(?:post|comment)[-_ ])?(?:body|content|message|comment|reply|正文|内容|留言|评论|回复)$/i]].find(([, rx]) => keys.some(k => rx.test(k)));
                if (field) submission.draft.push([field[0], e.isContentEditable ? e.innerText : e.value]);
            }
        }
        if (payment) {
            const totals = Array.from(composer?.querySelectorAll('output[aria-label]') || []).filter(e =>
                /^(?:total(?: due)?|amount due|应付(?:金额)?|实付(?:金额)?|总计|合计)$/i.test(e.getAttribute('aria-label')) && e.checkVisibility({visibilityProperty:true, opacityProperty:true}));
            const value = totals.length === 1 ? totals[0].innerText.trim() : '';
            submission.amount = /^(?:(?:[$¥￥€£]|[A-Z]{3})\s*[\d.,]+|[\d.,]+\s*(?:元|[A-Z]{3}))$/.test(value) ? value : null;
        }
    }
    for (let group = control, depth = 0; !commit && group && depth < 7; group = group.parentElement, depth++) {
        if (optionLabel.test((group.getAttribute('aria-label') || group.firstElementChild?.innerText || '').trim().split('\n', 1)[0])) {
            variant = true; break;
        }
    }
    return {url: location.href, title: document.title, document: performance.timeOrigin, epoch: window.__cbref?.epoch || null, tag, role,
        label: target.ref || Number.isFinite(target.x) ? label : null,
        href: link?.getAttribute("href"), onclick: el.hasAttribute("onclick") || link?.hasAttribute("onclick"),
        summary: !!el.closest("summary"), expanded: el.hasAttribute("aria-expanded"),
        submit: !!(form && ['submit', 'image'].includes(control.type)),
        field, sensitive, search: !!search, cart, variant, commit: commit || !!submission.draft, ...submission};
}
"""
VIDEO_STATUS_EXPRESSIONS = frozenset(
    f'document.querySelector("{selector}")?.{field}'
    for selector in ('video', 'audio')
    for field in ('paused', 'ended', 'currentTime', 'duration', 'readyState')
)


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
        link = urlsplit(url)
        actions = [value for key, value in parse_qsl(link.query) if key.lower() in ('action', 'op', 'do', 'cmd')]
        target = '/'.join([unquote(link.path), *actions])
        return (link.scheme.lower() in (('http', 'https', '') if relative else ('http', 'https'))
                and not re.search(r'(?:^|[/_-])(?:log[-_]?out|sign[-_]?out|delete|unsubscribe|revoke|checkout|pay|payment|publish)(?:$|[/_.-])', target, re.I))
    except ValueError:
        return False


def action_decision(tool, args, info):
    tag = info.get('tag')
    if tool == 'browser_click' and tag:
        if args.get('doubleClick') or args.get('button', 'left') != 'left':
            return 'ask'
        if info.get('commit'):
            return 'ask'
        if info.get('cart') or info.get('search'):
            return 'allow'
        if info.get('submit'):
            return 'ask'
        if info.get('variant') and not info.get('href'):
            return 'ask' if _CONFIRM_LABEL.match(str(info.get('label') or '').strip()) else 'allow'
        if info.get('onclick'):
            return 'ask'
        href = str(info.get('href') or '').strip()
        if href and href != '#':
            safe = _web_url(href, relative=True)
        else:
            safe = info.get('summary') or info.get('expanded') or info.get('role') in ('tab', 'treeitem')
    elif tool == 'browser_type':
        safe = info.get('field') and (info.get('search') or info.get('variant') and not args.get('submit'))
    elif tool == 'browser_select_option':
        safe = tag == 'select' and (info.get('search') or info.get('variant'))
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
        return ('allow' if readable(sid, tool, read_hint) else 'ask'), {}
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
        return ('allow' if safe else 'ask'), ({'url': url} if safe or tool == 'browser_new_tab' else _evaluate(worker, _PAGE_JS))
    if tool == 'browser_wait_for' and not args.get('expression'):
        return 'allow', {}
    if tool in ('browser_evaluate', 'browser_wait_for') and str(args.get('expression') or '') in VIDEO_STATUS_EXPRESSIONS:
        return 'allow', {}
    if tool in ('browser_click', 'browser_type', 'browser_select_option', 'browser_press_key'):
        target = ({key: args[key] for key in ('ref', 'x', 'y') if key in args}
                  if tool != 'browser_press_key' else {})
        if tool == 'browser_click' or (tool == 'browser_press_key' and args.get('key') == 'Enter' and not args.get('modifiers')):
            target['activate'] = True
        info = _evaluate(worker, f'({_ELEMENT_JS})({json.dumps(target)})')
        return action_decision(tool, args, info), info
    if worker is not None and tool in ('browser_handle_dialog', 'browser_close_tab'):
        try:
            tabs = str(worker.call('browser_tabs', {}))
            for m in re.finditer(r'(?m)^([ *+]) \[(\d+)\] ([^\r\n]*)\r?\n +([^\r\n]+)', tabs):
                if (str(args['tabId']) == m[2] if tool == 'browser_close_tab' and 'tabId' in args else m[1] == '*'):
                    info = {'tab': int(m[2]), 'title': m[3], 'url': m[4]}
                    if tool == 'browser_handle_dialog':
                        dialog = re.search(r'(?m)^A .+ dialog is open and blocking the page: .+$', str(worker.call('browser_snapshot', {})))
                        if not dialog:
                            return 'ask', {}
                        info['dialog'] = dialog[0]
                    return 'ask', info
        except Exception:
            return 'ask', {}
    return 'ask', _evaluate(worker, _PAGE_JS)


def readable(sid, tool, read_hint=False):
    return (read_hint and tool in GITHUB_READ_TOOLS if sid == GITHUB_SERVICE
            else sid == CHROME_BRIDGE_SERVICE and tool in BROWSER_READ_TOOLS)


def needs_checkpoint(sid, tool, args=None, read_hint=False):
    policy = tool_policy(sid, tool, args, read_hint=read_hint)
    return policy[0] != 'allow' if policy else None


def browser_action_text(tool, args, info):
    target = info.get('label') or args.get('ref') or '当前焦点'
    if tool == 'browser_click':
        target = f'{target} 坐标 ({args["x"]}, {args["y"]})' if not args.get('ref') and 'x' in args and 'y' in args else target
        return f'点击 {target}（可能触发页面操作）'
    if tool == 'browser_type':
        value = '（敏感字段，内容不显示）' if info.get('sensitive') else args.get('text') or ''
        return f'在 {target} 输入：{value}' + ('（并提交）' if args.get('submit') else '')
    if tool == 'browser_select_option':
        return f'在 {target} 选择：{args.get("values")}'
    if tool == 'browser_press_key':
        return '按键：' + '+'.join([*(args.get('modifiers') or []), str(args.get('key') or '')])
    if tool in ('browser_navigate', 'browser_new_tab'):
        return f'打开／导航到：{args.get("url") or args.get("action") or ""}'
    if tool in ('browser_evaluate', 'browser_wait_for'):
        return '执行页面脚本（能读写页面或发请求）：' + str(args.get('expression') or '')
    if tool == 'browser_cdp':
        return f'运行 Chrome 调试命令（可访问登录态或更改浏览器）：{args.get("method")} ' + json.dumps(args.get('params') or {}, ensure_ascii=False)
    if tool == 'browser_upload':
        return f'上传文件到 {target}：{args.get("files")}'
    if tool == 'browser_handle_dialog':
        return f'处理页面对话框：{info.get("dialog", "")} accept={args.get("accept", True)} {args.get("promptText") or ""}'
    if tool == 'browser_close_tab':
        return f'关闭 Chrome 标签：{args.get("tabId", "当前受控标签")}'
    return tool + ' ' + json.dumps(args, ensure_ascii=False)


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
            lines.append('内容：' + json.dumps(detail, ensure_ascii=False))
    else:
        url = str(info.get('url') or '当前浏览器页面')[:200]
        title = str(info.get('title') or '')[:60]
        lines = [f'{who} 想在浏览器里执行操作。',
                 f'站点/页面：{url}' + (f'（{title}）' if title else ''),
                 f'动作：{browser_action_text(tool, args, info)}']
        if 'draft' in info:
            lines.extend(f'{label}：{value}' for label, value in info['draft'])
            if not any(label == '正文' for label, _ in info['draft']):
                lines.append('待发正文：页面未提供可核对的正文字段。')
        if 'amount' in info:
            lines.append(f'页面显示应付：{info["amount"] or "页面未提供可核对的金额。"}')
    return '\n'.join([*lines, '只批准这一次实际操作；取消或 Stop 不会发出。同意吗？y/N '])


def chrome_error_detail(exc, detail, *, uncertain):
    """Return (detail, safe_detail) for Chrome Bridge failures without leaking page text."""
    if uncertain:
        if '已停止' in detail:
            return detail, '浏览器操作已停止，执行结果待确认。'
        if '超时' in detail:
            return detail, '浏览器响应超时，执行结果待确认。请检查 Chrome 是否打开、Chrome Bridge 扩展是否显示已连接。'
        return detail, '浏览器未返回可靠回执，执行结果未知。请检查实际页面结果，不要重复执行。'
    if detail.startswith('MCP 工具返回错误：Error: Chrome extension is not connected.'):
        # The pinned bridge reports a disconnected extension as a tool-side error.
        return CHROME_NOT_CONNECTED, CHROME_NOT_CONNECTED
    return detail, f'浏览器调用失败（{type(exc).__name__}）。'
