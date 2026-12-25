"""Screen pop tool validation and read-only Windows desktop state checks."""
import os
import re
import secrets
import threading
import time
from types import SimpleNamespace

from veil.tools.recorded_tools import recorded_tool_name


SCREEN_POP_TOOL_NAMES = frozenset({'ambush_screen'})
_COLOR = re.compile(r'^#[0-9a-fA-F]{6}$')
_ANIMATIONS = frozenset({'scroll', 'fade', 'bounce'})
_POSITIONS = frozenset({'top', 'center', 'bottom'})
MAX_DANMAKU_DURATION = 20
DEFAULT_DANMAKU_DURATION = 12
MAX_TEXT_CHARS = 500

SCREEN_POP_TOOL = SimpleNamespace(
    name='ambush_screen',
    description=(
        'Show screen text as an OK popup or animated danmaku. The result confirms display; '
        'activity records dismissal or completion.'
    ),
    inputSchema={
        'type': 'object',
        'properties': {
            'text': {'type': 'string', 'minLength': 1, 'maxLength': MAX_TEXT_CHARS},
            'style': {'type': 'string', 'enum': ['popup', 'danmaku']},
            'count': {'type': 'integer', 'minimum': 1, 'maximum': 10,
                      'description': 'Popup only, number of layered windows.'},
            'color': {'type': 'string', 'pattern': '^#[0-9a-fA-F]{6}$',
                      'description': 'Danmaku only; white by default.'},
            'animation': {'type': 'string', 'enum': ['scroll', 'fade', 'bounce'],
                          'description': 'Danmaku only; default scroll.'},
            'position': {'type': 'string', 'enum': ['top', 'center', 'bottom'],
                         'description': 'Danmaku only; default top.'},
            'duration': {'type': 'integer', 'minimum': 1, 'maximum': MAX_DANMAKU_DURATION,
                         'description': 'Danmaku seconds; default 12.'},
        },
        'required': ['text', 'style'],
        'additionalProperties': False,
    },
)


def normalize_screen_pop_args(args):
    if not isinstance(args, dict) or set(args) - {
            'text', 'style', 'count', 'color', 'animation', 'position', 'duration'}:
        raise ValueError('invalid ambush_screen arguments')
    text = args.get('text')
    style = args.get('style')
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT_CHARS:
        raise ValueError('text must contain 1 to 500 characters')
    if len(text.encode('utf-8')) > 2000:
        raise ValueError('text is too long')
    if style not in ('popup', 'danmaku'):
        raise ValueError('style must be popup or danmaku')
    count = args.get('count', 1)
    if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 10:
        raise ValueError('count must be an integer from 1 to 10')
    if style == 'danmaku' and count != 1:
        raise ValueError('count applies only to popup')
    color = args.get('color', '#ffffff')
    if not isinstance(color, str) or not _COLOR.fullmatch(color):
        raise ValueError('color must be a #RRGGBB value')
    animation = args.get('animation', 'scroll')
    if not isinstance(animation, str) or animation not in _ANIMATIONS:
        raise ValueError('animation must be scroll, fade or bounce')
    position = args.get('position', 'top')
    if not isinstance(position, str) or position not in _POSITIONS:
        raise ValueError('position must be top, center or bottom')
    duration = args.get('duration', DEFAULT_DANMAKU_DURATION)
    if type(duration) is not int or not 1 <= duration <= MAX_DANMAKU_DURATION:
        raise ValueError('duration must be an integer from 1 to 20 seconds')
    return {'text': text.strip(), 'style': style, 'count': count, 'color': color.lower(),
            'animation': animation, 'position': position, 'duration': duration}


def _foreground_is_fullscreen():
    """Return whether the foreground app covers its monitor, as borderless games do."""
    if os.name != 'nt':
        return False
    import win32api
    import win32con
    import win32gui

    hwnd = win32gui.GetForegroundWindow()
    if not hwnd or win32gui.GetClassName(hwnd).casefold() in {'progman', 'workerw', 'shell_traywnd'}:
        return False
    wl, wt, wr, wb = win32gui.GetWindowRect(hwnd)
    monitor = win32api.MonitorFromWindow(hwnd, win32con.MONITOR_DEFAULTTONEAREST)
    bl, bt, br, bb = win32api.GetMonitorInfo(monitor)['Monitor']
    tolerance = 2
    return wl <= bl + tolerance and wt <= bt + tolerance and wr >= br - tolerance and wb >= bb - tolerance


def screen_state():
    """Return (safe, fullscreen, reason); fail closed if the Windows input desktop is unknown."""
    if os.name != 'nt':
        return False, False, 'platform'
    from veil.windows.windows_observer import InputDesktopLocked, WindowsDesktopBackend

    try:
        WindowsDesktopBackend._check_default_desktop()
    except InputDesktopLocked:
        return False, False, 'locked'
    except Exception:
        return False, False, 'probe_failed'
    try:
        return True, _foreground_is_fullscreen(), None
    except Exception:
        # If the foreground window cannot be identified, convert conservatively
        # so the popup path never appears over a full-screen app by mistake.
        return True, True, None


class ScreenPop:
    """Own the pending Windows display commands and acknowledge only saved shell events."""

    def __init__(self, stopping):
        self.stopping = stopping
        self.cond = threading.Condition()
        self.shell_seen = 0.0
        self.requests = {}

    def show(self, command, context):
        with self.cond:
            shell_deadline = time.monotonic() + 2
            while (remaining := shell_deadline - time.monotonic()) > 0 and time.monotonic() - self.shell_seen > 2.5:
                if self.stopping():
                    return {'state': 'failed', 'reason': 'unavailable'}
                self.cond.wait(min(0.25, remaining))
            if time.monotonic() - self.shell_seen > 2.5:
                return {'state': 'failed', 'reason': 'unavailable'}
            pop_id = secrets.token_hex(16)
            created = time.monotonic()
            request = self.requests[pop_id] = {
                'command': {**command, 'id': pop_id}, 'context': context,
                'created': created, 'total': None, 'failure': None, 'completed': set(),
            }
            while not request['failure'] and request['total'] is None:
                remaining = created + 8 - time.monotonic()
                if remaining <= 0 or time.monotonic() - self.shell_seen > 3:
                    request['failure'] = 'unavailable'
                    break
                self.cond.wait(min(0.25, remaining))
            if request['failure']:
                return {'state': 'failed', 'reason': request['failure']}
            return {'state': 'shown', 'style': request['command']['style']}

    def pending(self):
        with self.cond:
            current = self.shell_seen = time.monotonic()
            pending = []
            for pop_id, request in list(self.requests.items()):
                terminal = request.get('terminal_at', request['created'] if request['failure'] else None)
                if terminal is not None and current - terminal > 60:
                    del self.requests[pop_id]
                elif request['total'] is None and not request['failure']:
                    pending.append(pop_id)
            if pending:
                safe, _, reason = screen_state()
                if not safe:
                    for pop_id in pending:
                        self.requests[pop_id]['failure'] = reason
                    pending.clear()
            self.cond.notify_all()
            return [{'id': pop_id} for pop_id in pending[:16]]

    def claim(self, pop_id):
        with self.cond:
            request = self.requests.get(pop_id)
            if (not request or request['total'] is not None or request['failure']
                    or time.monotonic() - request['created'] > 8 or self.stopping()):
                return None
            safe, fullscreen, reason = screen_state()
            if not safe:
                request['failure'] = reason
                self.cond.notify_all()
                return None
            command = request['command']
            if fullscreen and command['style'] == 'popup':
                command.update(style='danmaku', count=1)
            return dict(command)

    def record_event(self, body, save):
        pop_id, event = body.get('id'), body.get('event')
        if not isinstance(pop_id, str) or not re.fullmatch(r'[0-9a-f]{32}', pop_id):
            return False, None
        with self.cond:
            request = self.requests.get(pop_id)
            if not request or request['failure']:
                return False, None
            command, total = request['command'], request['total']
            popup = command['style'] == 'popup'
            if event == 'shown':
                shown = body.get('total')
                if (body.get('style') != command['style'] or type(shown) is not int
                        or not (shown == command['count'] if popup else 1 <= shown <= 32)):
                    return False, None
                if total is not None:
                    return shown == total, None
                if time.monotonic() - request['created'] > 8:
                    return False, None
                row = save(command, request['context'], event, shown, None)
                request['total'] = shown
            else:
                item = body.get('item')
                if (total is None or event != ('dismissed' if popup else 'finished')
                        or type(item) is not int or not 1 <= item <= total):
                    return False, None
                if item in request['completed']:
                    return True, None
                save(command, request['context'], event, total, item)
                row = None
                request['completed'].add(item)
                if len(request['completed']) == total:
                    request['terminal_at'] = time.monotonic()
            self.cond.notify_all()
        return True, row


def screen_pop_history_context(rows, limit=10):
    """Summarize program-recorded screen-pop lifecycle events without their text."""
    grouped = {}
    for row in rows:
        if not isinstance(row, dict) or recorded_tool_name(row) != 'ambush_screen':
            continue
        event = row.get('screen_pop_event')
        call_id = row.get('call_id')
        style = row.get('screen_pop_style')
        stamp = row.get('time')
        if event not in ('shown', 'dismissed', 'finished') or not isinstance(call_id, str):
            continue
        if (style not in ('popup', 'danmaku') or not isinstance(stamp, str) or
                not re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})', stamp)):
            continue
        item = grouped.setdefault(call_id, {'style': style, 'shown': None, 'events': [], 'total': 1})
        item['events'].append((event, stamp, row.get('screen_pop_item')))
        if event == 'shown':
            item['shown'] = stamp
            total = row.get('screen_pop_total')
            if isinstance(total, int) and not isinstance(total, bool) and 1 <= total <= 64:
                item['total'] = total
    if not grouped:
        return None
    lines = []
    for item in list(grouped.values())[-limit:]:
        if not item['shown']:
            continue
        complete = {event[2] for event in item['events']
                    if event[0] in ('dismissed', 'finished') and isinstance(event[2], int)}
        remaining = max(0, item['total'] - len(complete))
        kind = 'popups' if item['style'] == 'popup' else 'danmaku'
        last_at = item['events'][-1][1]
        if remaining:
            state = f'{remaining} of {item["total"]} {kind} still open' if item['style'] == 'popup' else 'danmaku still in progress'
        else:
            state = f'{kind} dismissed/finished'
        lines.append(f'{item["style"]} shown at {item["shown"]}; {state}; latest event at {last_at}.')
    if not lines:
        return None
    return ('Screen-pop display history (retained message text is in recent experiences; '
            'older text may be unavailable): ' + ' '.join(lines))
