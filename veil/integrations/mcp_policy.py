"""One approval policy for managed GitHub and Chrome Bridge MCP tools."""
import json
import re
import subprocess
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit

from veil.integrations.mcp_local import CHROME_BRIDGE_SERVICE, GITHUB_SERVICE
from veil.paths import PROJECT_ROOT

CHROME_NOT_CONNECTED = (
    'Chrome Bridge 未连接。若已配对且 Chrome 已关闭，打开 desktop_control，'
    '用应用发现找到 Chrome，将返回的 app_id 交给 open_app，'
    '然后重试 browser_new_tab；首次需加载并配对扩展。'
)
_CONFIRM_LABEL = re.compile(
    r'^(?:(?:confirm|ok|apply|continue|done|next)\b|\u786e\u5b9a|\u786e\u8ba4|\u5e94\u7528|\u7ee7\u7eed|\u5b8c\u6210)',
    re.IGNORECASE,
)
GITHUB_WORK_TOOLS = frozenset(('create_branch', 'push_files', 'create_or_update_file', 'delete_file', 'create_pull_request'))
_PRIVATE_REPO_PATH = re.compile(r'(?:^|/)(?:\.env(?!\.example$)[^/]*|\.git(?:/|$))|^(?:data|persona|\.github/workflows)/', re.I)
BROWSER_READ_TOOLS = frozenset(('browser_tabs', 'browser_snapshot', 'browser_text',
                               'browser_screenshot', 'browser_console'))
BROWSER_DIRECT_TOOLS = BROWSER_READ_TOOLS | {'browser_attach', 'browser_detach', 'browser_hover', 'browser_scroll'}
_PAGE_JS = '({url: location.href, title: document.title, document: performance.timeOrigin, epoch: window.__cbref?.epoch || null})'
_ELEMENT_JS = r"""
(target) => {
    const matches = target.text ? [...document.querySelectorAll('body *')].filter(e =>
        e.innerText?.trim() === target.text && ![...e.children].some(child => child.innerText?.trim() === target.text) &&
        e.checkVisibility({visibilityProperty:true,opacityProperty:true})) : [];
    const rect = matches.length === 1 ? matches[0].getBoundingClientRect() : null;
    const point = rect && rect.width && rect.height ? {x: rect.x + rect.width/2, y: rect.y + rect.height/2} : null;
    const hit = point && document.elementFromPoint(point.x, point.y);
    const el = target.text ? (hit && matches[0].contains(hit) ? hit : null) : target.ref ? window.__cbref?.map?.get(target.ref) :
        Number.isFinite(target.x) && Number.isFinite(target.y) ? document.elementFromPoint(target.x, target.y) :
        document.activeElement;
    if (!el?.isConnected) return {url: location.href, title: document.title, document: performance.timeOrigin, epoch: window.__cbref?.epoch || null};
    const link = el.closest("a");
    const control = el.closest('button,input,select,a,[role=button],[role=link],[role=tab],[role=treeitem],[role=radio],[role=option],[aria-label][tabindex]') || el;
    const tag = control.localName, role = control.getAttribute("role");
    const labels = [control.getAttribute("aria-label"), control.innerText, control.title, control.getAttribute("alt"),
        control.matches('input[type=button],input[type=submit]') ? control.value : null]
        .filter(Boolean).map(s => s.trim()).filter(Boolean);
    const label = (labels[0] || "").slice(0, 100);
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
    const actionLabels = labels.map(s => s.replace(/(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])/g, '').replace(/\s+/g, ' '));
    const cart = actionLabels.some(s => /^(add to (cart|basket|bag)|(?:\u52a0\u5165|\u52a0\u5165\u5230|\u6dfb\u52a0\u81f3|\u653e\u5165|\u52a0)(?:\u8d2d\u7269\u8f66|\u8d2d\u7269\u888b)|\u52a0\u8d2d)$/i.test(s));
    const commit = actionLabels.some(s => /buy now|check ?out|\bpurchase\b|place order|pay|submit|publish|send|sign out|log out|delete|unsubscribe|\btransfer\b|remove access|revoke|删除|注销|转账|授权|\u8d2d\u4e70|\u4e0b\u5355|\u4ed8\u6b3e|\u652f\u4ed8|\u7ed3\u8d26|\u63d0\u4ea4|\u53d1\u5e03|\u53d1\u9001/i.test(s));
    const submission = {};
    const nativeSubmit = !!(form && ['submit', 'image'].includes(control.type));
    // A QR-only handoff must identify that payment method, not merely a button saying Pay.
    const selectedMethods = [...(form || control.closest('dialog,[role=form]') || document).querySelectorAll('input[type=radio]:checked,[role=radio][aria-checked=true]')]
        .filter(e => e.checkVisibility({visibilityProperty:true,opacityProperty:true})).map(e => fieldKeys(e).join(' '));
    const directFunding = selectedMethods.some(label => /bank card|credit card|balance|passwordless|银行卡|信用卡|余额|花呗|免密/i.test(label));
    const qrHandoff = actionLabels.length > 0 && actionLabels.every(s => /^(?:show|generate|view) (?:payment )?qr code$|^(?:显示|生成|查看|获取)(?:付款|支付)?二维码$/i.test(s)) && !nativeSubmit;
    const prepareOrder = actionLabels.length > 0 && actionLabels.every(s => /^(?:create|submit) unpaid order$|^(?:创建|提交)未付款订单$/i.test(s));
    if (cart && (nativeSubmit || link?.href)) {
        const destination = new URL(nativeSubmit ? (control.hasAttribute('formaction') ? control.formAction : form.action) : link.href);
        const item = nativeSubmit && control.name === 'add-to-cart' ? control.value : destination.searchParams.get('add-to-cart');
        const cartPath = /\/(?:cart|basket|bag)\/(?:add|add-item|items)\/?$|\/add-to-(?:cart|basket|bag)\/?$/i.test(decodeURIComponent(destination.pathname));
        if (destination.origin === location.origin && (cartPath || /^[1-9]\d*$/.test(item))) submission.cartTarget = destination.href;
    }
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
    return {url: location.href, title: document.title, document: performance.timeOrigin, epoch: window.__cbref?.epoch || null, tag, role,
        label: target.text || target.ref || Number.isFinite(target.x) ? label : null,
        ...(target.text && point ? {point} : {}),
        href: link?.getAttribute("href"), nativeMedia: control.matches("video[controls],audio[controls]"),
        submit: nativeSubmit,
        field, sensitive, search: !!search, cart, qrHandoff, directFunding, prepareOrder, commit: commit || !!submission.draft, ...submission};
}
"""
_MEDIA = ('document.querySelector("video")', 'document.querySelector("audio")')
_MEDIA_STATUS = {f'{el}?.{field}' for el in _MEDIA for field in ('paused', 'ended', 'currentTime', 'duration', 'readyState')}
_MEDIA_CONTROL = {f'HTMLMediaElement.prototype.{method}.call({el})' for el in _MEDIA for method in ('play', 'pause')}


def parse_json_result(text):
    if not isinstance(text, str):
        return None
    try:
        data, _ = json.JSONDecoder().raw_decode(text.lstrip())
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _observe(worker, tool, args, should_stop):
    if should_stop is None:
        return worker.call(tool, args)
    if should_stop():
        raise InterruptedError('Browser observation stopped.')
    return worker.call(tool, args, should_stop=should_stop)


def _evaluate(worker, expression, should_stop):
    if worker is not None:
        try:
            return parse_json_result(_observe(worker, 'browser_evaluate', {'expression': expression}, should_stop)) or {}
        except Exception:
            return {'observation_failed': True}
    return {}


def _web_url(url, *, relative=False):
    try:
        link = urlsplit(url)
        actions = [value for key, value in parse_qsl(link.query) if key.lower() in ('action', 'op', 'do', 'cmd')]
        target = '/'.join([unquote(link.path), *actions])
        return (link.scheme.lower() in (('http', 'https', '') if relative else ('http', 'https'))
                and not re.search(r'(?:^|[/_-])(?:log[-_]?out|sign[-_]?out|delete|unsubscribe|revoke|checkout|pay|payment|purchase|(?:place|create|confirm|submit)[/_-]?orders?|orders?[/_-](?:create|confirm|submit|place)|publish)(?:$|[/_.-])', target, re.I))
    except ValueError:
        return False


def action_decision(tool, args, info):
    tag = info.get('tag')
    if tool == 'browser_click' and tag:
        if (info.get('commit') or info.get('submit') or info.get('cart')) and (args.get('doubleClick') or args.get('button', 'left') != 'left'):
            return 'ask'
        if not info.get('href') and (info.get('qrHandoff') and not info.get('submit') or info.get('prepareOrder')):
            return 'allow'
        if info.get('commit'):
            return 'ask'
        if info.get('cart'):
            href = str(info.get('href') or '').strip().lower()
            if not info.get('submit') and href in ('', '#', 'javascript:void(0)', 'javascript:void(0);', 'javascript:;'):
                return 'allow'
            return 'allow' if _web_url(info.get('cartTarget') or '') else 'ask'
        if info.get('search'):
            return 'allow'
        if tag in ('iframe', 'frame', 'object', 'embed') or info.get('submit') or info.get('sensitive') or (_CONFIRM_LABEL.match(str(info.get('label') or '').strip()) and not info.get('href')):
            return 'ask'
        href = str(info.get('href') or '').strip()
        # Direct ordinary native controls: labels are not an allowlist. Real submissions are handled above.
        safe = href.lower() in ('', '#', 'javascript:void(0)', 'javascript:void(0);', 'javascript:;') or _web_url(href, relative=True)
    elif tool == 'browser_type':
        safe = info.get('field') and not info.get('sensitive') and (not args.get('submit') or info.get('search'))
    elif tool == 'browser_select_option':
        safe = tag == 'select' and not info.get('sensitive')
    elif tool == 'browser_press_key':
        key, modifiers = args.get('key'), args.get('modifiers') or []
        safe = (key == 'Tab' and modifiers in ([], ['Shift'])) or (not modifiers and (
            key in ('Escape', 'PageDown', 'PageUp', 'Home', 'End', 'ArrowDown', 'ArrowUp', 'ArrowLeft', 'ArrowRight')
            or (key in ('Enter', 'Space', ' ') and (info.get('search') or tag in ('body', 'html')))
            or (key in ('Space', ' ') and info.get('nativeMedia'))))
    else:
        safe = False
    return 'allow' if safe else 'ask'


def github_work_scope(cfg):
    role, root = getattr(cfg, 'id', ''), getattr(cfg, 'root', None)
    if not root or Path(root).resolve() != PROJECT_ROOT or not re.fullmatch(r'[a-z0-9][a-z0-9_-]*', role or ''):
        return None

    def git(*args):
        return subprocess.check_output(
            ['git', *args], cwd=root, text=True, encoding='utf-8', errors='replace',
            stderr=subprocess.DEVNULL, timeout=2, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        ).strip()

    try:
        origin = git('config', '--local', '--get', 'remote.origin.url')
        remote = re.fullmatch(
            r'(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)([\w.-]+/[\w.-]+?)(?:\.git)?/?',
            origin, re.ASCII | re.I,
        )
        if remote:
            default = git('symbolic-ref', '--quiet', 'refs/remotes/origin/HEAD').removeprefix('refs/remotes/origin/')
            return remote[1].casefold(), f'veil/{role}/', default
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def github_work_allowed(tool, args, scope):
    if scope is None or not isinstance(args, dict) or tool not in GITHUB_WORK_TOOLS:
        return False
    repository, prefix, default = scope
    if f'{args.get("owner")}/{args.get("repo")}'.casefold() != repository:
        return False
    branch = args.get('head' if tool == 'create_pull_request' else 'branch')
    if (not isinstance(branch, str) or branch == default or not branch.startswith(prefix)
            or not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,63}', branch[len(prefix):])):
        return False
    if tool == 'create_pull_request':
        return args.get('base') == default and not args.get('reviewers') and 'head_repo' not in args
    if tool == 'create_branch':
        return args.get('from_branch', default) in ('', default)
    files = args.get('files') if tool == 'push_files' else [args]
    return bool(isinstance(files, list) and files and not args.get('allow_symlink_write') and all(
        isinstance(row, dict) and isinstance(path := row.get('path'), str) and path
        and not set(path.split('/')) & {'', '.', '..'}
        and '\\' not in path and not _PRIVATE_REPO_PATH.search(path) for row in files
    ))


def checkout_handoffs(cfg):
    """Owner-provided checkout preparation grants live only in this instance, never the repository defaults."""
    from dotenv import dotenv_values

    from veil.core.runtime_env import env_file
    try:
        grants = json.loads(dotenv_values(env_file(cfg), interpolate=False, encoding='utf-8-sig').get('VEIL_CHECKOUT_HANDOFFS') or '{}')
    except (OSError, ValueError, TypeError):
        return {}
    return grants if isinstance(grants, dict) else {}


def checkout_handoff_allowed(args, info, grants):
    if not grants or args.get('doubleClick') or args.get('button', 'left') != 'left' or info.get('sensitive') or info.get('directFunding'):
        return False
    try:
        u = urlsplit(info.get('url', ''))
        if u.scheme != 'https' or u.username or u.password or u.port not in (None, 443):
            return False
        stage = grants.get(f'https://{u.hostname}{u.path}')
    except ValueError:
        return False
    if str(info.get('href') or '').strip().lower() not in ('', '#', 'javascript:void(0)', 'javascript:void(0);', 'javascript:;'):
        return False
    label = str(info.get('label') or '').strip()
    if stage == 'entry':
        return not info.get('submit') and bool(re.fullmatch(r'立即购买|领券购买|buy now', label, re.I))
    # This is the merchant's explicitly approved order-review route, not the payment provider.
    return bool(stage == 'qr_cashier' and re.search(r'确认订单|order review', str(info.get('title') or ''), re.I)
                and re.fullmatch(r'(?:立即支付|立即付款|pay now)(?:\s*[¥￥$]\s*[\d.,]+)?', label, re.I))


def tool_policy(sid, tool, args=None, *, worker=None, read_hint=False, github_work=None, checkout_grants=None, should_stop=None):
    """Return (decision, page_info) for managed services, or None for others."""
    if sid == GITHUB_SERVICE:
        return ('allow' if readable(sid, tool, read_hint) or github_work_allowed(tool, args, github_work) else 'ask'), {}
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
        return ('allow' if safe else 'ask'), ({'url': url} if safe or tool == 'browser_new_tab' else _evaluate(worker, _PAGE_JS, should_stop))
    if tool in ('browser_evaluate', 'browser_wait_for'):
        expr = str(args.get('expression') or '')
        if expr in _MEDIA_STATUS or expr in (_MEDIA_CONTROL if tool == 'browser_evaluate' else ('',)):
            return 'allow', {}
    if tool in ('browser_click', 'browser_type', 'browser_select_option', 'browser_press_key'):
        target = ({key: args[key] for key in ('ref', 'x', 'y', 'text') if key in args and (key != 'text' or tool == 'browser_click')}
                  if tool != 'browser_press_key' else {})
        if tool == 'browser_click' or (tool == 'browser_press_key' and args.get('key') == 'Enter' and not args.get('modifiers')):
            target['activate'] = True
        info = _evaluate(worker, f'({_ELEMENT_JS})({json.dumps(target)})', should_stop)
        if tool == 'browser_click' and checkout_handoff_allowed(args, info, checkout_grants):
            return 'allow', info
        return action_decision(tool, args, info), info
    if worker is not None and tool in ('browser_handle_dialog', 'browser_close_tab'):
        try:
            tabs = str(_observe(worker, 'browser_tabs', {}, should_stop))
            for m in re.finditer(r'(?m)^([ *+]) \[(\d+)\] ([^\r\n]*)\r?\n +([^\r\n]+)', tabs):
                if (str(args['tabId']) == m[2] if tool == 'browser_close_tab' and 'tabId' in args else m[1] == '*'):
                    info = {'tab': int(m[2]), 'title': m[3], 'url': m[4]}
                    if tool == 'browser_handle_dialog':
                        dialog = re.search(r'(?m)^A .+ dialog is open and blocking the page: .+$', str(_observe(worker, 'browser_snapshot', {}, should_stop)))
                        if not dialog:
                            return 'ask', {}
                        info['dialog'] = dialog[0]
                    return 'ask', info
        except Exception:
            return 'ask', {'observation_failed': True}
    return 'ask', _evaluate(worker, _PAGE_JS, should_stop)


def readable(sid, tool, read_hint=False):
    return (read_hint is True if sid == GITHUB_SERVICE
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
    if uncertain and '已停止' in detail:
        return detail, '浏览器操作已停止，执行结果待确认。'
    if (uncertain and '超时' in detail) or detail.startswith('MCP 工具返回错误：Error: Browser command timed out after '):
        hint = ('浏览器响应超时，执行结果待确认。用 eye_window(view=list) 核对 Chrome 是否最小化或不在前台，'
                '并检查 Chrome Bridge 扩展连接。超时本身不能确定原因。')
        return hint, hint
    if uncertain:
        return detail, '浏览器未返回可靠回执，执行结果未知。请检查实际页面结果，不要重复执行。'
    if detail.startswith('MCP 工具返回错误：Error: Chrome extension is not connected.'):
        # The pinned bridge reports a disconnected extension as a tool-side error.
        return CHROME_NOT_CONNECTED, CHROME_NOT_CONNECTED
    return detail, f'浏览器调用失败（{type(exc).__name__}）。'
