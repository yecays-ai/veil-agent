"""Conservative appointment capture from one completed chat turn."""
from collections import deque
from datetime import date, timedelta
import json
import logging
import secrets
import threading

from veil import prompts
from veil.core.agent_types import (
    LifeNotice,
    UserError,
    character_can_read_chat,
    character_chat_text,
    identity_text,
    now,
)
from veil.core.model_settings import request_config
from veil.life.life_records import TIME_RE, _ok_date


def _visible_message(row):
    return character_can_read_chat(row) and not row.get('recalled') and not row.get('deleted')


def _in_window(day, today, end):
    return _ok_date(day) and today <= date.fromisoformat(day) <= end


class CalendarAgreements:
    def __init__(self, chat, output):
        self.chat = chat
        self.output = output
        self.lock = threading.Lock()
        self.pending = deque()
        self.worker = None

    def consider(self, user, reply, *, user_events=None):
        if not isinstance(user, str) or not isinstance(reply, str):
            return
        try:
            if not self.chat.life_records.auto_record_enabled():
                return
            recent = self.chat.store.read_tail(self.chat.path, 6)
        except (OSError, ValueError, UserError):
            return

        context = [
            {'role': row['role'], 'content': character_chat_text(row.get('content', ''), row.get('message_id'))}
            for row in recent
            if row.get('role') in ('user', 'assistant') and _visible_message(row)
        ]
        sources = {
            row['message_id']: row.get('content', '')
            for row in (*recent, *(user_events or ()))
            if row.get('message_id') and row.get('role') in ('user', 'assistant') and _visible_message(row)
        }
        if user_events:
            user = '\n'.join(
                character_chat_text(row.get('content', ''), row.get('message_id'))
                for row in user_events
                if _visible_message(row)
            )
        else:
            user = character_chat_text(user)
        reply = character_chat_text(reply)

        with self.lock:
            self.pending.append((user, reply, context, sources))
            if self.worker is not None and self.worker.is_alive():
                return
            self.worker = threading.Thread(target=self._drain, daemon=True)
            self.worker.start()

    def _drain(self):
        while True:
            with self.lock:
                if not self.pending:
                    self.worker = None
                    return
                job = self.pending.popleft()
            self._process(*job)

    def take_notice(self):
        chat = self.chat
        with chat.store.mutex:
            pending = getattr(chat, 'pending_calendar_context', None)
            if not pending:
                return None
            chat.pending_calendar_context = None
            row, notice = pending
            try:
                if row in chat.life_records.read():
                    return notice
            except (OSError, ValueError):
                logging.exception('Could not confirm calendar update')
        return None

    def _plan_change(self, decision, existing, today, end):
        action = decision.get('action')
        if action == 'create':
            day = decision.get('date')
            title = decision.get('title')
            when = decision.get('time', '')
            remind = decision.get('remind', False)
            if (
                not _in_window(day, today, end)
                or not isinstance(title, str)
                or not title.strip()
                or len(title) > 240
                or not isinstance(when, str)
                or (when and not TIME_RE.fullmatch(when))
                or type(remind) is not bool
                or (remind and not when)
            ):
                return None
            match = next(
                (
                    r for r in existing
                    if r.get('date') == day
                    and r.get('time', '') == when
                    and r.get('title', '').casefold() == title.casefold()
                ),
                None,
            )
            if match is not None and match.get('state') != 'cancelled':
                return None
            if match is not None:
                body = {'id': match['id'], 'state': 'active'}
                if 'remind' in decision:
                    body['remind'] = remind
            else:
                body = {'kind': 'event', 'title': title, 'date': day, 'time': when, 'remind': remind}
            notice = f"已记到日历：{day} {when + ' ' if when else ''}{title}"
            return body, match, notice

        if action in ('update', 'cancel'):
            matches = [r for r in existing if r.get('id') == decision.get('id')]
            if len(matches) != 1:
                return None
            before = matches[0]
            body = {'id': before['id']}
            if action == 'cancel':
                body['state'] = 'cancelled'
            else:
                for key in ('date', 'time', 'title'):
                    if key in decision:
                        body[key] = decision[key]
                if len(body) == 1:
                    return None
                if 'date' in body and not _in_window(body['date'], today, end):
                    return None
            prefix = '已标为取消：' if action == 'cancel' else '已改日历：'
            return body, before, prefix + body.get('title', before['title'])

        return None

    def _process(self, user, reply, context, sources=None):
        chat = self.chat
        try:
            if not chat.life_records.auto_record_enabled():
                return
            today = date.fromisoformat(now()[:10])
            end = today + timedelta(days=60)
            existing = [
                r for r in chat.life_records.read()
                if r.get('kind') == 'event' and today.isoformat() <= r.get('date', '') <= end.isoformat()
            ]
            instruction = prompts.fill(identity_text(prompts.text('life.calendar.agreement'), chat.cfg), {
                'today': f'{today.isoformat()} ({today.strftime("%A")})',
                'existing': json.dumps(
                    [{k: r[k] for k in ('id', 'title', 'date', 'time', 'state', 'remind') if k in r} for r in existing],
                    ensure_ascii=False,
                ),
                'recent_chat': json.dumps(context, ensure_ascii=False),
                'current_turn': json.dumps({'user': user, 'assistant': reply}, ensure_ascii=False),
            })
            cfg = request_config(chat.cfg, 'peter', 512, ceiling=True)
            output = chat.budget.request_model(
                cfg, chat.model, [{'role': 'user', 'content': instruction}],
                accounting='calendar-agreement', category='calendar_agreements',
                json_output=True, thinking='prefer_disabled',
            )[0]
            decision = json.loads(output)
            if decision.get('action') == 'none':
                return
            planned = self._plan_change(decision, existing, today, end)
            if planned is None:
                return
            body, before, notice = planned
            undo_id = secrets.token_hex(12)
            # A later chat turn is fine. An edit, recall or deletion of the input invalidates this decision.
            with chat.store.mutex:
                if not chat.life_records.auto_record_enabled():
                    return
                if sources:
                    current = {
                        r['message_id']: r.get('content', '')
                        for r in chat.store.read_incremental(chat.path)
                        if r.get('message_id') in sources and _visible_message(r)
                    }
                    if current != sources:
                        return
                row = chat.life_records.write(
                    body, 'character', auto=True, undo_id=undo_id,
                    expected_revision=before.get('revision', 0) if before else None,
                )
                chat.pending_calendar_context = (row, notice)
            line = LifeNotice(notice, row['id'])
            line.calendar_undo_id = undo_id
            line.calendar_can_remind = bool(row.get('time') and not row.get('remind') and row.get('state') == 'active')
            self.output(line)
        except Exception as exc:
            try:
                chat.store.append(
                    f'{chat.cfg.id}/calendar-agreements.jsonl',
                    {'at': now(), 'error': type(exc).__name__},
                )
            except (OSError, UserError):
                logging.exception('Could not record calendar processing failure')
