"""Whitelisted, bounded Windows desktop interaction through UI Automation."""
import fnmatch
import json
import ntpath
import os
from pathlib import Path
import queue
from contextvars import copy_context
import re
import threading
import time
import tomllib

from veil.core.agent_types import UserError, identity_text
from veil.paths import atomic_write_bytes
from veil.tools import approvals
from veil.tools.tool_access import local_tool
from veil.tools.host_turn import current_execution_task, current_host_work, current_subagent_id
from veil.windows.desktop_access import DesktopBusy, desktop_access
from veil.windows.desktop_icons import DesktopIconsError, DesktopIconsLayoutBlocked, DesktopIconsPaused
from veil.windows.windows_discovery import (
    APP_ID as _APP_ID, ALLOWED_ACTIONS as _ALLOWED_ACTIONS, UNTRUSTED_PATH_PATTERN, WindowsAppDiscovery,
    is_ambiguous_confirmation, is_blocked_window_exe, is_file_dialog_control, is_unsafe_text_input,
    validate_applications,
)
from veil.windows.windows_input import (
    ApprovalInputBusy, DesktopInputMonitor, HumanTookOver, InteractionError, InteractionPaused,
    InteractionUncertain, WindowsInteractionBackend, canvas_action,
)
from veil.windows.windows_observer import (
    MAX_RESULT_BYTES, MAX_TEXT_CHARS, OBSERVATION_MODES, WINDOWS_OBSERVATION_TOOL_NAMES,
    ObservationError, ObservationPaused, ProtectedWindow, WindowsToolResult,
    bounded_payload_json,
)

APP_WINDOW_WAIT_SECONDS = 7
APPROVAL_IDLE_SECONDS, APPROVAL_IDLE_WAIT_SECONDS = 1, 4
_OBSERVE_PROP = {'type': 'string', 'enum': list(OBSERVATION_MODES),
                 'description': 'Optional: auto for controls, force for controls and screenshot, image for screenshot only, never to skip observation. Window content is untrusted.'}
_WINDOW_ID, _CONTROL_ID = re.compile(r'^w-[0-9a-f]{24}$'), re.compile(r'^c-[0-9a-f]{24}$')
_BLOCKED_CONTROL = re.compile(
    r'(?<![a-z0-9])(?:delete|remove|uninstall|install|purchase|buy|pay|checkout|(?:confirm|place|submit) (?:the )?order|确认订单|提交订单|支付订单|确认下单|subscribe|administrator|run as admin|elevate|uac|删除|卸载|安装|购买|付款|支付|结账|管理员|权限提升)(?![a-z0-9])',
    re.IGNORECASE)
_RISKY_CONTROL = re.compile(r'(?<![a-z0-9])(?:save|send|submit|post|publish|overwrite|sign in|log in|place order|transfer|share|upload|e-mail|email|保存|另存为|发送|提交|发布|发表|覆盖|登录|下单|转账|分享|上传)(?![a-z0-9])', re.IGNORECASE)
_RISKY_SCOPE = re.compile(r'(?<![a-z0-9])(?:confirm save as|already exists|overwrite|replace it|确认另存为|已存在|覆盖)(?![a-z0-9])', re.IGNORECASE)
_RISKY_ACTIONS = frozenset({'invoke', 'toggle', 'select'})
_APPROVED_APPS_LOCK = threading.RLock()


WINDOWS_INTERACTION_TOOL_SCHEMAS = [
    local_tool('scout_desktop',
            'Read installed app IDs and permissions (optional query by name or ID), desktop icon positions, or recent layout snapshot IDs for tidy_icons.',
            {'view': {'type': 'string', 'enum': ['apps', 'icons', 'snapshots']}, 'query': {'type': 'string'},
             'offset': {'type': 'integer', 'minimum': 0, 'description': 'Use next_offset for more apps or icons.'}}, ('view',)),
    local_tool('open_app',
            'Open or reuse+activate an app by app_id (auto-discovers installed apps if needed). Pass observe=auto for controls or force for controls and a clickable screenshot.',
            {'app_id': {'type': 'string', 'description': 'Exact app_id from scout_desktop (apps), approved apps, or role settings.'},
             'observe': _OBSERVE_PROP},
            ('app_id',)),
    local_tool('herd_window',
            'Activate (also restores minimized), minimize, or restore an eligible window. Pass observe=auto for controls or force for controls and a clickable screenshot with activate/restore.',
            {'app_id': {'type': 'string'}, 'window_id': {'type': 'string', 'description': 'Exact current window_id.'},
             'action': {'type': 'string', 'enum': ['activate', 'minimize', 'restore']},
             'observe': _OBSERVE_PROP},
            ('app_id', 'window_id', 'action')),
    local_tool('poke_control',
            'Act on a UIA control_id or clickable screenshot frame_id + x,y. Returns available same-app post-action state (after) when observation is enabled; pass observe=auto for fresh controls or force for controls and a screenshot frame. Unknown/external writes need approval; OS/security, payment, deletion and installation are blocked. Stop or human input wins.',
            {'app_id': {'type': 'string'}, 'window_id': {'type': 'string', 'description': 'Exact current window_id.'},
             'control_id': {'type': 'string', 'description': 'Exact control_id from a fresh observation.'},
             'action': {'type': 'string', 'enum': ['invoke', 'select', 'toggle', 'expand', 'collapse', 'set_text', 'visual_click', 'visual_double_click', 'visual_scroll']},
             'text': {'type': 'string', 'description': 'Required for set_text; replaces the entire value.'},
             'frame_id': {'type': 'string', 'description': 'Screenshot frame_id for visual actions only.'},
             'x': {'type': 'integer'}, 'y': {'type': 'integer'},
             'steps': {'type': 'integer', 'description': 'For visual_scroll only: -3 to 3 wheel steps, positive goes up.'},
             'observe': _OBSERVE_PROP},
            ('app_id', 'window_id', 'action')),
    local_tool('poke_canvas',
            'Draw or click with the mouse on an active, allowlisted window canvas (such as Paint), or save the canvas directly to your Lab. Actions: click at (x, y); drag from (x, y) to (to_x, to_y); stroke along points [[x1, y1], [x2, y2], ...] or strokes [[[x, y], ...], ...]; save_to_lab saves the canvas as PNG into Lab (e.g. lab_path="drawings/sun.png"). All coordinates are strictly verified to stay within window client area. Stops immediately if the user moves the mouse or hits the keyboard.',
            {'app_id': {'type': 'string', 'description': 'Exact id from allowlisted or discovered apps (e.g. mspaint).'},
             'window_id': {'type': 'string', 'description': 'Exact current window_id.'},
             'action': {'type': 'string', 'enum': ['click', 'drag', 'stroke', 'save_to_lab'],
                        'description': 'Canvas action to perform: click, drag, stroke, or save_to_lab.'},
             'x': {'type': 'integer', 'description': 'Starting X pixel inside window client bounds.'},
             'y': {'type': 'integer', 'description': 'Starting Y pixel inside window client bounds.'},
             'to_x': {'type': 'integer', 'description': 'Ending X pixel for drag inside window client bounds.'},
             'to_y': {'type': 'integer', 'description': 'Ending Y pixel for drag inside window client bounds.'},
             'points': {'type': 'array', 'items': {'type': 'array', 'items': {'type': 'integer'}, 'minItems': 2, 'maxItems': 2},
                        'description': 'List of [x, y] coordinates inside window client bounds for stroke drawing.'},
             'strokes': {'type': 'array', 'items': {'type': 'array', 'items': {'type': 'array', 'items': {'type': 'integer'}, 'minItems': 2, 'maxItems': 2}, 'minItems': 2},
                         'description': 'List of strokes (each stroke is a list of [x, y] coordinates).'},
             'lab_path': {'type': 'string', 'description': 'Destination relative path in Lab for save_to_lab (e.g. drawings/sun.png).'}},
            ('app_id', 'window_id', 'action')),
    local_tool('tidy_icons',
            'Reposition up to 50 desktop icons in screen pixels, saving a snapshot. Or restore by snapshot ID or "last". Files stay put.',
            {'moves': {'type': 'array', 'items': {'type': 'object', 'properties': {
                'icon_id': {'type': 'string', 'description': 'ID from scout_desktop (icons).'},
                'x': {'type': 'integer', 'description': 'Screen X pixel.'},
                'y': {'type': 'integer', 'description': 'Screen Y pixel.'},
            }, 'required': ['icon_id', 'x', 'y'], 'additionalProperties': False}},
             'restore': {'type': 'string'}}),
]
WINDOWS_INTERACTION_TOOL_NAMES = frozenset(tool.name for tool in WINDOWS_INTERACTION_TOOL_SCHEMAS)
WINDOWS_DESKTOP_TOOL_NAMES = WINDOWS_OBSERVATION_TOOL_NAMES | WINDOWS_INTERACTION_TOOL_NAMES


def _read_approved_apps(path):
    try:
        rows = json.loads(Path(path).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise UserError(f'已批准软件记录读不出来：{exc}') from exc
    try:
        _validated_approved_apps(rows)
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise UserError('已批准软件记录结构不对。') from exc
    return rows


def _validated_approved_apps(rows):
    if rows == {}:
        return {}
    actions = WindowsInteractionTools.APPROVED_ACTIONS
    return validate_applications({
        app_id: {'label': r['label'], 'process_paths': r['process_paths'],
                 'actions': actions if r.get('text_input') is True else [a for a in actions if a != 'set_text']}
        for app_id, r in rows.items()
    })


def list_approved_apps(path, configured_ids=()):
    return [{'app_id': aid, 'label': str(r.get('label', aid))[:60], 'text_input': r.get('text_input') is True}
            for aid, r in _read_approved_apps(path).items() if aid not in configured_ids]


def _write_approved_apps(path, rows):
    atomic_write_bytes(Path(path), json.dumps(rows, ensure_ascii=False, indent=1).encode('utf-8'), sync_parent=False)


def remove_approved_app(path, app_id):
    with _APPROVED_APPS_LOCK:
        rows = _read_approved_apps(path)
        if app_id not in rows:
            return False
        del rows[app_id]
        _write_approved_apps(path, rows)
        return True


def load_application_allowlist(root, character_id, settings):
    if not isinstance(settings, dict) or settings.get('enabled') is not True:
        return {}
    filename = settings.get('apps_file')
    if not isinstance(filename, str) or not filename.endswith('.toml') or Path(filename).name != filename or filename in ('', '.', '..'):
        raise ValueError('windows_interaction.apps_file must name a local TOML file.')
    char_root = (Path(root) / 'characters' / character_id).resolve()
    cfg_path = (char_root / filename).resolve()
    if not cfg_path.is_relative_to(char_root):
        raise ValueError('The Windows application allowlist must remain inside this character folder.')
    with cfg_path.open('rb') as stream:
        return validate_applications(tomllib.load(stream).get('applications'))


def _needs_approval(action, meta):
    if action not in _RISKY_ACTIONS:
        return False
    own = f"{meta.get('name') or ''} {meta.get('automation_id') or ''}"
    return bool(_RISKY_CONTROL.search(own) or _RISKY_SCOPE.search(' '.join(meta.get('ancestor_labels', ()))))


def _approval_control_label(meta):
    val = f'{meta.get("type", "control")} {meta.get("name") or "(unnamed control)"}'
    return re.sub(r'\s+', ' ', ''.join(c if ord(c) >= 32 and ord(c) != 127 else ' ' for c in val)).strip()[:200]


def _approval_refusal(reason, summary, cfg, denied_msg, denied_detail):
    text, state = approvals.refusal(reason, cfg, denied_msg)
    if reason == 'denied':
        detail = identity_text(denied_detail, cfg)
    elif reason == 'not_asked':
        detail = identity_text(f'{summary} 自主活动时不询问 {{user_name}}；未操作。', cfg)
    else:
        detail = f'{summary} {text}'
    return WindowsToolResult(text, activity_detail=detail), state


class WindowsInteractionTools:
    APPROVED_ACTIONS = list(_ALLOWED_ACTIONS)

    def __init__(self, enabled, applications, *, max_result_bytes=8192, backend=None,
                 platform_enabled=None, idle_seconds=3, timeout_seconds=8, input_monitor=None,
                 discovery=None, desktop_icons_backend=None,
                 store=None, character_id=None, lab=None, approved_apps_path=None, cfg=None, observer=None):
        self.enabled = enabled is True
        self.platform_enabled = (os.name == 'nt') if platform_enabled is None else bool(platform_enabled)
        self.applications = dict(applications or {})
        self.configured_app_ids = frozenset(self.applications)
        self.discovery = discovery or WindowsAppDiscovery(
            allow_browsers=(getattr(cfg, 'web', None) or {}).get('enabled') is True)
        self.discovered_applications = {}
        self.approved_apps_path = Path(approved_apps_path) if approved_apps_path else None
        self._load_approved_apps()
        self.backend = backend or WindowsInteractionBackend()
        self.observer = observer
        self.max_result_bytes = max(512, min(int(max_result_bytes), MAX_RESULT_BYTES))
        self.idle_seconds = max(1, min(int(idle_seconds), 30))
        self.timeout_seconds = max(1, min(int(timeout_seconds), 8))
        self.input_monitor = input_monitor or DesktopInputMonitor()
        self.store, self.cfg, self.character_id = store, cfg, character_id or 'default'
        self.lab = Path(lab) if lab else (Path(store.root) / self.character_id / 'lab' if store and hasattr(store, 'root') else None)
        self.desktop_icons_manager = None
        if desktop_icons_backend is not None or (self.platform_enabled and os.name == 'nt'):
            from veil.windows.desktop_icons import DesktopIconsManager
            self.desktop_icons_manager = DesktopIconsManager(store, self.character_id, desktop_icons_backend, cfg=cfg)
        self.tools = list(WINDOWS_INTERACTION_TOOL_SCHEMAS) if self.enabled and self.platform_enabled else []

    def _load_approved_apps(self):
        if self.approved_apps_path is None or not self.approved_apps_path.is_file():
            return
        try:
            loaded = _validated_approved_apps(_read_approved_apps(self.approved_apps_path))
        except UserError:
            return
        for aid, app in loaded.items():
            self.applications.setdefault(aid, app)

    def _save_approved_app(self, aid, label, pattern):
        if self.approved_apps_path is None:
            return
        rows = _read_approved_apps(self.approved_apps_path)
        rows[aid] = {'label': label, 'process_paths': [pattern], 'text_input': True}
        _write_approved_apps(self.approved_apps_path, rows)

    def _approve_candidate(self, candidate):
        aid, label, pattern = candidate['app_id'], candidate['label'], candidate['pattern']
        validated = _validated_approved_apps({aid: {'label': label, 'process_paths': [pattern], 'text_input': True}})
        with _APPROVED_APPS_LOCK:
            self._save_approved_app(aid, label, pattern)
            self.applications.update(validated)

    def revoke_approved_app(self, app_id):
        with _APPROVED_APPS_LOCK:
            if self.approved_apps_path is None or app_id in self.configured_app_ids or not remove_approved_app(self.approved_apps_path, app_id):
                return False
            self.applications.pop(app_id, None)
            self.discovered_applications.pop(app_id, None)
            return True

    def candidate_for_window(self, window):
        path = str(window.get('process_path', '') or '')
        if not path or self.application_id_for(window):
            return None
        norm = ntpath.normcase(ntpath.normpath(path))
        if is_blocked_window_exe(norm) or UNTRUSTED_PATH_PATTERN.search(norm):
            return None
        stem = re.sub(r'[^a-z0-9_-]', '', ntpath.splitext(ntpath.basename(norm))[0].casefold())[:31]
        if not _APP_ID.fullmatch(stem) or stem in self.applications or stem in self.discovered_applications:
            return None
        match = re.fullmatch(r'(?i)(.*\\apps\\2\.0\\)(?:[^\\]+\\)+([^\\]+\.exe)', path)
        pattern = match.group(1) + '*\\' + match.group(2) if match else path
        return {'app_id': stem, 'label': str(window.get('app') or window.get('process') or stem)[:60], 'pattern': pattern}

    def list_candidates(self):
        try:
            windows = self.backend.list_windows(lambda: False)
        except Exception:
            return []
        found = {}
        for w in windows:
            if c := self.candidate_for_window(w):
                found.setdefault(c['app_id'], c)
        return list(found.values())

    def approve_open_app(self, app_id):
        if app_id in self.configured_app_ids:
            return False
        if self.approved_apps_path is not None:
            with _APPROVED_APPS_LOCK:
                rows = _read_approved_apps(self.approved_apps_path)
                if app_id in rows:
                    rows[app_id]['text_input'] = True
                    validated = _validated_approved_apps(rows)[app_id]
                    _write_approved_apps(self.approved_apps_path, rows)
                    self.applications[app_id] = validated
                    return True
        cand = next((c for c in self.list_candidates() if c['app_id'] == app_id), None)
        if cand is None:
            return False
        self._approve_candidate(cand)
        return True

    def _candidate_window(self, app_id, window_id, stopped):
        selected = next((w for w in self.backend.list_windows(stopped) if w.get('id') == window_id), None)
        candidate = self.candidate_for_window(selected) if selected else None
        if candidate and candidate['app_id'] == app_id:
            return selected, candidate
        return None, None

    def _ensure_approved(self, app_id, window_id, approval, stopped, summary):
        if self.get_app(app_id) or not self._valid_window_id(window_id):
            return None
        selected, cand = self._candidate_window(app_id, window_id, stopped)
        if not cand:
            return None
        if approval is None:
            return WindowsToolResult('This app is not on the allowlist and no approval can be asked here.', activity_detail=f'{summary} 软件未获批准。'), '被拒绝'
        title = str(selected.get('title') or '').strip()[:40]
        shown = f'{title}（{cand["label"]}）' if title else cand['label']
        scope = {'op': 'windows_allow_app', 'app_id': app_id, 'pattern': cand['pattern']}
        prompt = identity_text(f'{{character_name}} 想操作「{shown}」：点击这个软件的按钮、切换和展开窗口，并在非密码/非敏感输入框中输入常规文字。同意后会记住，以后不再问。同意吗？y/N ', self.cfg)
        try:
            approvals.authorize_now(approval, kind='permission', summary=shown, scope=scope, prompt=prompt, should_stop=stopped)
        except approvals.ApprovalDenied as exc:
            return _approval_refusal(exc.reason, summary, self.cfg,
                                     '{user_name} did not approve this app; nothing was done.',
                                     f'{summary} {{user_name}} 未批准该软件；未操作。')
        try:
            self._approve_candidate(cand)
        except (OSError, ValueError, UserError):
            return WindowsToolResult('Could not save this approval; the window was not changed.', activity_detail=f'{summary} 软件授权未能保存；未操作。'), '被拒绝'
        return None

    def get_app(self, app_id):
        return (self.applications.get(app_id) or self.discovered_applications.get(app_id)) if isinstance(app_id, str) else None

    def application_id_for(self, window, *, known_only=False):
        path = str(window.get('process_path', ''))
        if not path:
            return None
        norm = ntpath.normcase(ntpath.normpath(path))
        for aid, app in self.applications.items():
            if any(fnmatch.fnmatchcase(norm, ntpath.normcase(ntpath.normpath(p))) for p in app['process_paths']):
                return aid
        if known_only:
            return None
        for aid, app in self.discovered_applications.items():
            for p in app['process_paths']:
                np = ntpath.normcase(ntpath.normpath(p))
                if fnmatch.fnmatchcase(norm, np) and (norm == np or (not is_blocked_window_exe(norm) and not UNTRUSTED_PATH_PATTERN.search(norm))):
                    return aid
        return None

    def preview_summary(self, name, args):
        if name == 'scout_desktop':
            return 'Desktop icons inspection' if isinstance(args, dict) and args.get('view') in ('icons', 'snapshots') else 'Windows application discovery'
        if name == 'tidy_icons':
            return 'Desktop icons restore' if isinstance(args, dict) and 'restore' in args else 'Desktop icons arrangement'
        app = self.get_app(args.get('app_id') if isinstance(args, dict) else None)
        if name == 'poke_canvas':
            return f'{app["label"]} canvas action' if app else 'Windows canvas action'
        if name == 'open_app' and app:
            return f'{app["label"]} launch'
        return app['label'] if app else 'Windows application'

    @staticmethod
    def _is_stopped(should_stop, cancelled):
        if cancelled.is_set():
            return True
        if not should_stop:
            return False
        try:
            return bool(should_stop())
        except Exception:
            return True

    def _run(self, operation, summary, should_stop, *, timeout, side_effect, after_action=None):
        cancelled, rq = threading.Event(), queue.SimpleQueue()

        def worker():
            try:
                with desktop_access(timeout=0.1):
                    if self._is_stopped(should_stop, cancelled):
                        raise InteractionPaused('The autonomous activity was paused.')
                    def stopped():
                        return self._is_stopped(should_stop, cancelled)
                    result = operation(stopped)
                    rq.put((result, None))
                    if after_action:
                        rq.put((after_action(result, stopped), None))
            except BaseException as exc:
                rq.put((None, exc))

        threading.Thread(target=copy_context().run, args=(worker,), name='veil-windows-interaction', daemon=True).start()
        try:
            result, error = rq.get(timeout=timeout)
        except queue.Empty:
            cancelled.set()
            text = ('The Windows action timed out; its result is uncertain. Do not repeat it. Observe the target window before deciding what to do next.'
                    if side_effect else 'The Windows UIA lookup timed out; no action was performed.')
            return WindowsToolResult(text, activity_detail=f'{summary} 操作超时；未自动重试。'), '结果未确认' if side_effect else '出错'
        if after_action and error is None:
            # Observation has its own deadlines. Keep the desktop lock and the completed receipt.
            enriched, observation_error = rq.get()
            if observation_error is None:
                return enriched, None
            payload, _, detail, activity = result
            payload['observation_note'] = 'Post-action observation failed.'
            return self._success(payload, detail, activity), None
        return self._error(error, summary) if error is not None else (result, None)

    def _error(self, error, summary, side_effect=True):
        if isinstance(error, approvals.ApprovalDenied):
            return _approval_refusal(error.reason, summary, self.cfg,
                                     '{user_name} did not approve this action; the window was not changed.',
                                     f'{summary} {{user_name}} 未批准 UIA 动作；未操作。')
        table = (
            (DesktopIconsLayoutBlocked, lambda e: str(e), '自动排列阻止调整。', '被拒绝'),
            (DesktopIconsPaused, lambda e: 'Desktop icons operation was interrupted by user activity.', '用户操作打断。', '中断'),
            (DesktopIconsError, lambda e: str(e), '桌面图标操作失败。', '出错'),
            (DesktopBusy, lambda e: 'The shared Windows desktop is busy. No action was performed; retry after it is free.', '桌面互斥锁忙；未操作。', '被拒绝'),
            (ApprovalInputBusy, lambda e: str(e), '已批准，但批准后鼠标键盘一直在动；未操作。', '中断'),
            ((InteractionPaused, ObservationPaused),
             lambda e: 'Recent human input or a pause request has priority. Windows interaction stopped before another action.',
             '人工操作优先或自主活动暂停；已停止后续操作。', '中断'),
            (HumanTookOver, lambda e: 'Human keyboard or mouse activity was detected during the action. No further desktop action was started.',
             '检测到人工接管；已停止后续操作。', '中断'),
            (InteractionUncertain, lambda e: f'{e} Observe the target window before deciding what to do next.',
             '操作结果未确认；未自动重试。', '结果未确认'),
            (ProtectedWindow, lambda e: 'This window or control may contain credentials or protected security content. No interaction was performed.',
             '凭据或安全界面被拦截。', '被拒绝'),
            (ImportError, lambda e: 'Windows UI Automation is unavailable. Close VEIL, rerun setup.bat, and restart it; no desktop action was performed.',
             'UI Automation 组件不可用；未操作。', '出错'),
        )
        for cls, msg_fn, detail, state in table:
            if isinstance(error, cls):
                return WindowsToolResult(msg_fn(error), activity_detail=f'{summary} {detail}'), state
        if isinstance(error, (ObservationError, InteractionError, ValueError)):
            return WindowsToolResult(str(error), activity_detail=f'{summary} {str(error)[:180]}'), ('被拒绝' if isinstance(error, ValueError) else '出错')
        return WindowsToolResult('Windows interaction failed safely. The target was not retried.', activity_detail=f'{summary} 操作失败；未自动重试。'), '出错'

    def _success(self, payload, detail, summary, *, image_data_uri=None):
        result = WindowsToolResult(bounded_payload_json(payload, detail, self.max_result_bytes),
                                   image_data_uri=image_data_uri, activity_detail=summary)
        result.outcome_verified = payload.get('outcome_verified', payload.get('confirmed'))
        return result

    def _run_observed(self, op, summary, should_stop, observe, *, task_app=False):
        def enrich(receipt, stopped):
            payload, before_title, detail, activity = receipt
            app = self.get_app(payload['app_id'])
            image = None
            if observe != 'never':
                if self.observer is not None and (app.get('can_observe', True) if app else task_app):
                    image = self.observer.append_action_state(payload, before_title, observe, stopped)
                elif observe:
                    payload['observation_note'] = 'Observation is unavailable for this application.'
            return self._success(payload, detail, activity, image_data_uri=image)

        return self._run(op, summary, should_stop, timeout=self.timeout_seconds, side_effect=True, after_action=enrich)

    def _discover_into_cache(self, stopped):
        items = self.discovery.discover_applications(existing_apps=self.applications)
        if stopped():
            raise InteractionPaused('Application discovery was stopped.')
        # A wildcard approval can match several launchers. Keep those choices distinct.
        matches = {}
        for item in items:
            if item.get('launch_path') and item['can_interact'] and item['can_launch']:
                known = self.application_id_for({'process_path': item['launch_path']}, known_only=True)
                if known and known not in self.configured_app_ids:
                    matches.setdefault(known, []).append(item)
        for known, choices in matches.items():
            if len(choices) == 1:
                choices[0]['app_id'] = known
        self.discovered_applications = {item['app_id']: item for item in items}
        return items

    @staticmethod
    def _valid_window_id(value):
        return isinstance(value, str) and bool(_WINDOW_ID.fullmatch(value))

    def _selected_window(self, app_id, window_id, stopped):
        if not self.get_app(app_id):
            raise ObservationError('The requested app_id is not in this character’s Windows allowlist or discovered applications.')
        if not self._valid_window_id(window_id):
            raise ObservationError('Use an exact window_id returned by eye_window (view=list or foreground).')
        selected = next((i for i in self.backend.list_windows(stopped) if i.get('id') == window_id), None)
        if selected is None:
            raise ObservationError('The selected window is closed or changed. List windows again; no title-based fallback is allowed.')
        if self.application_id_for(selected) != app_id:
            raise ObservationError('The selected window process path does not match the requested application.')
        return selected

    def _wait_for_idle_after_approval(self, stopped):
        deadline = time.monotonic() + APPROVAL_IDLE_WAIT_SECONDS
        while self.input_monitor.idle_seconds() < APPROVAL_IDLE_SECONDS:
            if stopped():
                raise InteractionPaused('The autonomous activity was paused.')
            if time.monotonic() >= deadline:
                raise ApprovalInputBusy(identity_text(
                    '{user_name} approved, but her mouse or keyboard stayed busy afterwards, so nothing was done. '
                    'Ask her to let go of the mouse for a moment and request the action again.', self.cfg))
            time.sleep(0.1)

    def _check_before_action(self, stopped, *, approved=False):
        if stopped():
            raise InteractionPaused('The autonomous activity was paused.')
        self.backend._check_default_desktop()
        if approved:
            self._wait_for_idle_after_approval(stopped)
        snap = self.input_monitor.snapshot()
        if not approved:
            self.input_monitor.require_idle(self.idle_seconds)
        if self.input_monitor.changed_since(snap):
            raise HumanTookOver('Human input arrived during the pre-action idle check.')
        return snap

    def _run_action_with_input_guard(self, action, stopped, *, approved=False):
        snap = self._check_before_action(stopped, approved=approved)
        res = action(stopped, snap)
        if self.input_monitor.changed_since(snap) or stopped():
            raise InteractionUncertain('The action was already sent, then human input or a pause arrived; its result is uncertain. Do not repeat it automatically.')
        return res, snap

    def _desktop_icon_stop(self, stopped):
        snap = self.input_monitor.snapshot() if self.input_monitor else None
        return lambda: bool((stopped and stopped()) or (self.input_monitor and snap is not None and self.input_monitor.changed_since(snap)))

    def invoke(self, name, args, approval=None, *, should_stop=None, owner_task=False, autonomous=False):
        summary = self.preview_summary(name, args)
        if not self.enabled or not self.platform_enabled or name not in WINDOWS_INTERACTION_TOOL_NAMES or name not in {t.name for t in self.tools}:
            return WindowsToolResult('Windows interaction is unavailable for this character, platform, or desktop configuration.', activity_detail=f'{summary} 桌面交互当前不可用。'), '被拒绝', summary
        if not isinstance(args, dict):
            return WindowsToolResult('A JSON object of arguments is required.', activity_detail=f'{summary} 参数无效：参数必须是一个 JSON 对象。',
                                     fix='Call it again with one JSON object of arguments.', received=args), '被拒绝', summary
        work = current_host_work()
        local_actor = not current_subagent_id()
        task_access = (local_actor and (work is None or work.valid(self.character_id))
                       and (autonomous or bool(owner_task and current_execution_task())))
        if work is not None and local_actor:
            caller_stop = should_stop
            should_stop = lambda: not work.valid(self.character_id) or bool(caller_stop and caller_stop())
        handlers = {
            'scout_desktop': lambda: self._scout(args, should_stop, summary),
            'tidy_icons': lambda: self._desktop_icons_arrange(args, should_stop, summary),
            'open_app': lambda: self._launch(args, should_stop, summary, task_access),
            'herd_window': lambda: self._manage(args, approval, should_stop, summary, task_access=task_access),
            'poke_control': lambda: self._control_action(args, approval, should_stop, summary, task_access=task_access),
            'poke_canvas': lambda: canvas_action(self, args, should_stop, summary),
        }
        result, state = handlers[name]()
        return result, state or '成功', summary

    def _scout(self, args, should_stop, summary):
        icons = args.get('view') in ('icons', 'snapshots') and 'query' not in args
        if not icons and args.get('view') != 'apps':
            return WindowsToolResult('Use view=icons, snapshots or apps. Only apps accept query.', activity_detail='参数无效。'), '被拒绝'
        offset = args.get('offset', 0)
        if set(args) - {'view', 'query', 'offset'} or type(offset) is not int or offset < 0 or not isinstance(args.get('query', ''), str):
            return WindowsToolResult('Invalid arguments. Optional query must be a string.', activity_detail='参数无效。'), '被拒绝'
        query = (args.get('query') or '').strip().lower()

        def op(stopped):
            if stopped():
                raise InteractionPaused('The autonomous activity was paused.')
            if icons:
                if self.desktop_icons_manager is None:
                    raise InteractionError('Windows desktop icons are unavailable.')
                if args['view'] == 'snapshots':
                    rows = self.desktop_icons_manager.list_snapshots()
                    items = [{k: r.get(k) for k in ('snapshot_id', 'created_at', 'trigger', 'icon_count')} for r in rows[offset:]]
                    return self._success({'snapshots': items, 'offset': offset, 'total': len(rows)}, 'Recent layouts', summary)
                data = self.desktop_icons_manager.read_desktop()
                page = data['icons'][offset:]
                data.update(icons=page, offset=offset, total=data['count'], count=len(page))
                return self._success(data, f'读取桌面图标 {data["total"]} 个（自动排列: {"开启" if data["metrics"]["auto_arrange"] else "关闭"}）。',
                                     f'已读取 {data["total"]} 个桌面图标布局。')
            items = self._discover_into_cache(stopped)
            matches = [{'app_id': i['app_id'], 'name': i['label'], 'can_launch': i['can_launch'],
                        'can_observe': i['can_observe'], 'can_interact': i['can_interact']}
                       for i in items if not query or query in i['app_id'].lower() or query in i['label'].lower()]
            page = matches[offset:]
            return self._success({'applications': page, 'offset': offset, 'count': len(page),
                                  'total': len(matches), 'query': query or None},
                                 f'发现 Windows 软件 {len(matches)} 款（可启动 {sum(m["can_launch"] for m in matches)} 款）。',
                                 f'已发现 {len(matches)} 款可用应用。')

        return self._run(op, summary, should_stop, timeout=self.timeout_seconds, side_effect=False)

    def _desktop_icons_arrange(self, args, should_stop, summary):
        if self.desktop_icons_manager is None:
            return 'Windows desktop icons are unavailable.', '被拒绝', summary
        if set(args) == {'restore'} and isinstance(snapshot := args['restore'], str) and snapshot:
            return self._move_icons(self.desktop_icons_manager.restore_snapshot,
                                    {} if snapshot == 'last' else {'snapshot_id': snapshot}, should_stop, summary)
        moves = args.get('moves')
        if set(args) != {'moves'} or not isinstance(moves, list) or not moves:
            return WindowsToolResult('tidy_icons requires moves or restore.', activity_detail='参数无效。'), '被拒绝'
        if len(moves) > 50:
            return WindowsToolResult('moves list exceeds maximum allowed (50).', activity_detail='参数过多。'), '被拒绝'
        if any(not isinstance(m, dict) or not isinstance(m.get('icon_id'), str) or type(m.get('x')) is not int or type(m.get('y')) is not int for m in moves):
            return WindowsToolResult('Each move must specify icon_id (str), x (int), and y (int).', activity_detail='参数无效。'), '被拒绝'

        return self._move_icons(self.desktop_icons_manager.arrange_icons, {'moves': moves}, should_stop, summary)

    def _move_icons(self, operation, args, should_stop, summary):
        def op(stopped):
            return operation(**args, should_stop=self._desktop_icon_stop(stopped))

        result, error = self._run(op, summary, should_stop, timeout=self.timeout_seconds, side_effect=True)
        if error:
            return result, error
        status = result['status']
        if 'restored_count' in result:
            action, label, count = '恢复', '目标', result['restored_count']
        else:
            action, label, count = '整理', '备份', result['moved_count']
        if status in ('no_match', 'conflict_blocked'):
            msg, state = result['message'], '被拒绝'
        elif status == 'success':
            msg, state = f'已{action} {count} 个桌面图标。', '成功'
        elif status == 'partial':
            reason = '已中断' if result['interrupted'] else '未全部完成'
            msg, state = f'图标{action}{reason}，已确认 {count} 个到位。', '部分完成'
        elif status == 'interrupted':
            msg, state = f'图标{action}已中断，未移动图标。', '中断'
        elif status == 'failed':
            msg, state = f'图标{action}失败，未移动图标。', '出错'
        else:
            msg, state = f'图标{action}后的坐标未确认，请先重新读取桌面。', '结果未确认'
        if result.get('obstructions'):
            msg += '（屏幕上可能看不到变化）'
        return self._success(result, f'{msg}（{label}快照: {result["snapshot_id"]}）', msg), state

    def _launch(self, args, should_stop, summary, task_access):
        observe = args.get('observe')
        if (set(args) - {'app_id', 'observe'} or not isinstance(args.get('app_id'), str)
                or (observe is not None and observe not in OBSERVATION_MODES)):
            return WindowsToolResult('Use the exact app_id of a configured or discovered launchable app (optional observe: auto/force/never).', activity_detail='参数无效。'), '被拒绝'
        app_id = args['app_id']
        app = self.get_app(app_id)
        if app is None and _APP_ID.fullmatch(app_id):
            scan, error = self._run(self._discover_into_cache, summary, should_stop, timeout=self.timeout_seconds, side_effect=False)
            if error:
                return scan, error
            app = self.get_app(app_id)
        if app is None:
            return WindowsToolResult('That app_id was not configured or discovered; no executable was started.', activity_detail=f'{summary} 未找到该应用。'), '被拒绝'
        if app.get('discovered') and not (app.get('can_launch') and (app.get('can_interact') or task_access)):
            return WindowsToolResult('This discovered application cannot be launched in the current desktop task; nothing was started.', activity_detail=f'{summary} 安全规则拒绝启动。'), '被拒绝'

        def op(stop):
            windows = [i for i in self.backend.list_windows(stop) if self.application_id_for(i) == app['app_id']]
            # Registered package activation restores tray/minimized apps through Windows itself.
            if windows and not (app.get('activation_id') and all('minimized' in i.get('state', '') for i in windows)):
                fg = [i for i in windows if i.get('foreground')]
                if len(fg) == 1 or len(windows) == 1:
                    selected = fg[0] if len(fg) == 1 else windows[0]
                else:
                    raise ObservationError('Several windows of this app are open. Select an exact window_id before activation.')
                res, _ = self._run_action_with_input_guard(
                    lambda s, sn: self.backend.manage_window(selected, 'activate', s, self.input_monitor, sn), stop)
                payload = {'app_id': app_id, 'application': app['label'], 'window_id': selected['id'],
                           'reused': True, 'confirmed': res['confirmed']}
                return payload, None, '已有窗口已复用并切换到前台。', f'{app["label"]} 已复用现有窗口。'
            launch_app = app
            if not app.get('launch_path') and app_id not in self.configured_app_ids:
                candidates = self.discovered_applications.values() if self.discovered_applications else self._discover_into_cache(stop)
                matches = [c for c in candidates if c['can_launch'] and c['can_interact'] and
                           self.application_id_for({'process_path': c['launch_path']}) == app_id]
                if len(matches) == 1:
                    launch_app = matches[0]
            _, snap = self._run_action_with_input_guard(
                lambda s, sn: self.backend.start_application(launch_app, s, self.input_monitor, sn), stop)
            deadline = time.monotonic() + APP_WINDOW_WAIT_SECONDS
            while time.monotonic() < deadline:
                if stop() or self.input_monitor.changed_since(snap):
                    raise InteractionUncertain('The app was started before the activity stopped; do not launch it again automatically.')
                try:
                    visible = self.backend.list_windows(stop)
                except (ObservationPaused, InteractionPaused) as exc:
                    raise InteractionUncertain('The app was started, but the window lookup was interrupted.') from exc
                matches = [i for i in visible if self.application_id_for(i) == app['app_id'] and 'minimized' not in i.get('state', '')]
                if matches:
                    fg = [i for i in matches if i.get('foreground')]
                    sel = fg[0] if len(fg) == 1 else matches[0]
                    if self.input_monitor.changed_since(snap):
                        raise InteractionUncertain('Human input arrived after the app was started, before its window was confirmed.')
                    payload = {'app_id': app_id, 'application': app['label'], 'window_id': sel['id'],
                               'reused': bool(windows), 'confirmed': True}
                    return payload, None, '应用窗口已出现，并已按程序路径确认身份。', f'{app["label"]} 已启动并确认窗口。'
                time.sleep(0.1)
            raise InteractionUncertain('The app process was started but its matching window did not appear before timeout; do not launch it again automatically.')

        return self._run_observed(op, summary, should_stop, observe)

    def _action_window(self, app_id, window_id, action, stopped, *, task_app=False):
        if task_app:
            if stopped():
                raise InteractionPaused('The desktop task was stopped.')
            selected, candidate = self._candidate_window(app_id, window_id, stopped)
            if not candidate:
                raise ObservationError('The current window is not an eligible task application.')
            return selected, {**candidate, 'discovered': True}
        app = self.get_app(app_id)
        if not app or action not in app['actions']:
            raise ObservationError('This app or action is not authorized.')
        return self._selected_window(app_id, window_id, stopped), app

    def _manage(self, args, approval, should_stop, summary, *, task_access=False):
        action, observe = args.get('action'), args.get('observe')
        if (set(args) - {'app_id', 'window_id', 'action', 'observe'}
                or not isinstance(args.get('app_id'), str)
                or not self._valid_window_id(args.get('window_id'))
                or action not in ('activate', 'minimize', 'restore')
                or (observe is not None and (observe not in OBSERVATION_MODES or action == 'minimize'))):
            return WindowsToolResult('Use an app_id, exact window_id, and activate/minimize/restore action (observe is optional for activate/restore).', activity_detail='参数无效。'), '被拒绝'
        app_id, window_id = args['app_id'], args['window_id']
        task_app = bool(task_access and not self.get_app(app_id))
        if not task_app:
            if (refusal := self._ensure_approved(app_id, window_id, approval, should_stop or (lambda: False), summary)) is not None:
                return refusal
            app = self.get_app(app_id)
            if not app or action not in app['actions']:
                return WindowsToolResult('This app or window action is not authorized.', activity_detail=f'{summary} 窗口动作未授权。'), '被拒绝'

        def op(stop):
            sel, app = self._action_window(app_id, window_id, action, stop, task_app=task_app)
            res, _ = self._run_action_with_input_guard(
                lambda s, sn: self.backend.manage_window(sel, action, s, self.input_monitor, sn), stop)
            payload = {'app_id': app_id, 'window_id': sel['id'], 'action': action,
                       'confirmed': res['confirmed'], 'verification': res['verification']}
            return payload, None, '窗口动作完成并已核对当前状态。', f'{app["label"]} 窗口 {action} 已核验。'

        return self._run_observed(op, summary, should_stop, observe, task_app=task_app)

    @staticmethod
    def _control_refusal(app, selected, meta, action):
        if app.get('discovered'):
            if is_file_dialog_control(meta, selected):
                return 'This control is inside a file open/save dialog. File dialog operations are prohibited on discovered apps to protect files.', '文件对话框被程序拒绝。'
            if action == 'invoke' and is_ambiguous_confirmation(meta, selected):
                return 'Generic confirmation button in unverified context is rejected for safety.', '模糊确认按钮被程序拒绝。'
        if action == 'set_text' and is_unsafe_text_input(meta):
            return 'Text input on path, command or address fields was refused.', '危险文本输入被程序拒绝。'
        if _BLOCKED_CONTROL.search(' '.join((meta.get('name', ''), meta.get('automation_id', ''), *meta.get('ancestor_labels', ())))):
            return 'This control can delete, install, purchase or request administrator access. The action is blocked.', '高风险动作被程序拒绝。'
        return None

    def _visual_action(self, args, approval, should_stop, summary, *, task_access):
        app_id, window_id, action = (args.get(k) for k in ('app_id', 'window_id', 'action'))
        frame_id, x, y, observe = (args.get(k) for k in ('frame_id', 'x', 'y', 'observe'))
        scrolling = action == 'visual_scroll'
        clicks = 2 if action == 'visual_double_click' else 1
        steps = args.get('steps') if scrolling else 0
        required = {'app_id', 'window_id', 'action', 'frame_id', 'x', 'y'} | ({'steps'} if scrolling else set())
        if (not required.issubset(args) or set(args) - (required | {'observe'})
                or (observe is not None and observe not in OBSERVATION_MODES)
                or not isinstance(app_id, str) or not self._valid_window_id(window_id)
                or not isinstance(frame_id, str) or not re.fullmatch('[0-9a-f]{24}', frame_id)
                or any(type(v) is not int or v < 0 for v in (x, y))
                or type(steps) is not int or (scrolling and (not steps or abs(steps) > 3))):
            return WindowsToolResult('For visual input use app_id, window_id, action, fresh frame_id and original image pixels x,y. Use steps only for visual_scroll; do not send control_id or text.'), '被拒绝'
        if not task_access:
            return WindowsToolResult('Visual input requires an active authorized desktop task.'), '被拒绝'
        task_app = not self.get_app(app_id)

        def classify(selected, app, meta):
            if is_file_dialog_control(meta, selected) or _BLOCKED_CONTROL.search(selected.get('title') or ''):
                raise ValueError('A protected or high-risk target cannot receive visual input.')
            help_text = (meta.get('help_text') or '').strip()
            if _BLOCKED_CONTROL.search(help_text):
                raise ValueError('A protected or high-risk target cannot receive visual input.')
            if refusal := self._control_refusal(app, selected, meta, 'invoke'):
                raise ValueError(refusal[0])
            return not (_needs_approval('invoke', meta) or _RISKY_CONTROL.search(help_text)
                        or any(_RISKY_CONTROL.fullmatch(label.strip()) for label in meta.get('ancestor_labels', ()))
                        or is_ambiguous_confirmation(meta, selected))

        def action_window(stop):
            if not self.enabled:
                raise ObservationError('Windows interaction is no longer enabled.')
            selected, app = self._action_window(app_id, window_id, 'invoke', stop, task_app=task_app)
            if not task_app and app.get('discovered') and not app.get('can_interact'):
                raise ObservationError('This discovered application is observation-only.')
            return selected, app

        def target(stop):
            selected, app = action_window(stop)
            geometry, point, meta = self.backend.visual_click_target(selected, frame_id, (x, y), stop)
            return selected, app, geometry, point, meta, classify(selected, app, meta)

        prepared, error = self._run(target, summary, should_stop, timeout=self.timeout_seconds, side_effect=False)
        if error:
            return prepared, error
        selected, app, geometry, point, original, direct = prepared

        def validate_control(current, current_app, meta):
            # Players may recreate the same button and change timers or bounds on hover.
            changed = (meta.get('type') != original.get('type') or
                       (meta.get('name') and original.get('name') and meta['name'] != original['name']))
            if (classify(current, current_app, meta) != direct or changed
                    or (not direct and (meta, current.get('title')) != (original, selected.get('title')))):
                raise ObservationError('The target changed. Observe it again; no action was performed.')

        grant = None
        scope = {'op': 'windows_visual_input', **{k: v for k, v in args.items() if k != 'observe'}}
        verb = '滚动' if scrolling else '双击' if clicks == 2 else '点击'
        if not direct:
            label = (original.get('name') or '').strip()
            label = (label if label != app['label'] else '') or (original.get('help_text') or '').strip() or '控件用途不明'
            label += f'，截图坐标 ({x}, {y})'
            grant = approvals.ask_now(
                approval, kind='action', summary=label, scope=scope, should_stop=should_stop,
                prompt=f'{app["label"]}：{verb}「{label}」。同意这一次吗？y/N ')
            if grant.status != approvals.STATUS_APPROVED:
                return _approval_refusal(grant.reason, summary, self.cfg, 'No visual input was approved.',
                                         '{user_name} 未批准这次视觉操作；未执行。')

        def op(stop):
            before_title = selected.get('title')
            def dispatch(stopped, snapshot):
                nonlocal before_title
                current_geometry, current_point = geometry, point
                if grant is None:
                    current, current_app = action_window(stopped)
                else:
                    current, current_app, current_geometry, current_point, fresh, _ = target(stopped)
                    validate_control(current, current_app, fresh)
                    approvals.consume(grant, expected_kind='action', expected_scope=scope, should_stop=stopped)
                before_title = current.get('title')
                self.backend.apply_visual_input(
                    current, current_geometry, current_point, stopped, self.input_monitor, snapshot, steps, clicks=clicks,
                    validate_control=lambda latest, meta: validate_control(latest, current_app, meta))
            self._run_action_with_input_guard(dispatch, stop, approved=grant is not None)
            payload = {'app_id': app_id, 'window_id': window_id, 'action': action,
                       'dispatch_confirmed': True, 'outcome_verified': False}
            return payload, before_title, f'已发出一次鼠标{verb}，请核对结果，不要直接重复。', f'{app["label"]} 已发出{verb}，未核验应用结果。'

        return self._run_observed(op, summary, should_stop, observe, task_app=task_app)

    def _control_action(self, args, approval, should_stop, summary, *, task_access=False):
        action, observe = args.get('action'), args.get('observe')
        if action in ('visual_click', 'visual_double_click', 'visual_scroll'):
            return self._visual_action(args, approval, should_stop, summary, task_access=task_access)
        if (set(args) - {'app_id', 'window_id', 'control_id', 'action', 'text', 'observe'}
                or not {'app_id', 'window_id', 'control_id', 'action'}.issubset(args)
                or (observe is not None and observe not in OBSERVATION_MODES)
                or not isinstance(args.get('app_id'), str) or not self._valid_window_id(args.get('window_id'))
                or not isinstance(args.get('control_id'), str) or not _CONTROL_ID.fullmatch(args['control_id'])
                or action not in _ALLOWED_ACTIONS):
            return WindowsToolResult('Use the app_id and window_id from the current window, a fresh control_id and a supported action.', activity_detail='参数无效。'), '被拒绝'
        if action == 'set_text':
            tv = args.get('text')
            if not isinstance(tv, str) or len(tv) > MAX_TEXT_CHARS or '\x00' in tv:
                return WindowsToolResult(f'text must be a string of at most {MAX_TEXT_CHARS} characters without NUL.', activity_detail='文本输入参数无效。'), '被拒绝'
        elif 'text' in args:
            return WindowsToolResult('text is accepted only for set_text.', activity_detail='参数无效。'), '被拒绝'
        app_id, window_id, control_id = (args[k] for k in ('app_id', 'window_id', 'control_id'))
        task_app = bool(task_access and not self.get_app(app_id))
        if not task_app:
            if (refusal := self._ensure_approved(app_id, window_id, approval, should_stop or (lambda: False), summary)) is not None:
                return refusal
            app = self.get_app(app_id)
            if app is None or action not in app['actions']:
                return WindowsToolResult('This app or UIA action is not authorized.', activity_detail=f'{summary} UIA 动作未授权。'), '被拒绝'
            if app.get('discovered') and not app.get('can_interact'):
                return WindowsToolResult('This discovered application has observation-only permissions; interaction is not authorized.', activity_detail=f'{summary} 交互权限未开放。'), '被拒绝'
        if should_stop and should_stop():
            return WindowsToolResult('The autonomous activity is paused; no desktop action was started.', activity_detail=f'{summary} 自主活动暂停；未操作。'), '中断'

        def inspect(stopped):
            window, app = self._action_window(app_id, window_id, action, stopped, task_app=task_app)
            return window, app, self.backend.inspect_control(window, control_id, stopped)

        inspected, err = self._run(inspect, summary, should_stop, timeout=3, side_effect=False)
        if err is not None:
            return inspected, err
        selected, app, meta = inspected
        if refusal := self._control_refusal(app, selected, meta, action):
            return WindowsToolResult(refusal[0], activity_detail=f'{summary} {refusal[1]}'), '被拒绝'
        patterns = meta.get('patterns', ())
        if action not in patterns and not (action in ('expand', 'collapse') and 'expand-collapse' in patterns):
            if action != 'set_text' or ('value' not in patterns and meta.get('type') not in ('EditControl', 'DocumentControl')):
                return WindowsToolResult('The current control does not advertise the requested UIA pattern.', activity_detail=f'{summary} 控件不支持该 UIA 模式。'), '被拒绝'
        if action == 'set_text' and (meta['type'] not in ('EditControl', 'DocumentControl') or meta.get('read_only')):
            return WindowsToolResult('Text replacement is limited to writable UIA Edit or Document controls.', activity_detail=f'{summary} 文本控件不可写。'), '被拒绝'

        needs = _needs_approval(action, meta)
        scope = {'op': 'windows_uia_action', 'app_id': app['app_id'], 'window_id': args['window_id'], 'control_id': args['control_id'], 'action': action}
        grant = None
        if needs:
            if approval is None:
                return WindowsToolResult(identity_text('Saving, sending, submitting or overwriting needs {user_name} approval, and none can be asked here; the window was not changed.', self.cfg),
                                         activity_detail=identity_text(f'{summary} 需要 {{user_name}} 明确批准。', self.cfg)), '被拒绝'
            label = _approval_control_label(meta)
            grant = approvals.ask_now(approval, kind='action', summary=label, scope=scope, should_stop=should_stop,
                                      prompt=identity_text(f'{{character_name}} 想在{app["label"]}里点「{label}」（保存、发送、提交或覆盖类操作）。同意这一次吗？y/N ', self.cfg))
            if grant.status != approvals.STATUS_APPROVED:
                return _approval_refusal(grant.reason, summary, self.cfg,
                                         '{user_name} did not approve this action; the window was not changed.',
                                         f'{summary} {{user_name}} 未批准 UIA 动作；未操作。')

        def op(stop):
            cur, current_app = self._action_window(app_id, window_id, action, stop, task_app=task_app)
            if not self.enabled or (not task_app and current_app.get('discovered') and not current_app.get('can_interact')):
                raise ObservationError('This app or UIA action is no longer authorized.')

            def validate_control(current, fresh, stopped):
                if any(fresh.get(k) != meta.get(k) for k in ('type', 'automation_id', 'name', 'parent_type', 'ancestor_labels')):
                    raise ObservationError('The selected control changed. Observe it again; no action was performed.')
                if refusal := self._control_refusal(current_app, current, fresh, action):
                    raise ObservationError(refusal[0])
                if grant is not None:
                    if current.get('title') != selected.get('title'):
                        raise ObservationError('The window changed after approval; no action was performed.')
                    approvals.consume(grant, expected_kind='action', expected_scope=scope, should_stop=stopped)

            before_title = cur.get('title')
            text_val = args.get('text') if action == 'set_text' else None
            res, _ = self._run_action_with_input_guard(
                lambda s, sn: self.backend.apply_control_action(
                    cur, control_id, action, text_val, s, self.input_monitor, sn, validate_control=validate_control),
                stop, approved=needs)
            payload = {'app_id': app['app_id'], 'window_id': window_id, 'control_id': control_id, 'action': action}
            if action == 'invoke' and res.get('dispatch_confirmed') is True:
                payload.update(res)
                return payload, before_title, '已发出控件动作，请核对结果，不要直接重复。', f'{app["label"]} 已发出 UIA invoke，未核验应用结果。'
            if res.get('confirmed') is not True:
                raise InteractionUncertain('The action was attempted but its resulting UIA state could not be confirmed; do not repeat it automatically.')
            payload.update(confirmed=True, verification=res.get('verification'))
            if action == 'set_text':
                payload.update(text_matches=True, text_characters=len(text_val))
            return payload, before_title, '控件动作已执行并重新读取 UIA 状态确认。', f'{app["label"]} UIA {action} 已核验；未记录控件文字。'

        return self._run_observed(op, summary, should_stop, observe, task_app=task_app)
