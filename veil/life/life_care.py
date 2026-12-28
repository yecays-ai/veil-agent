"""One sleep agreement per role, with an independent next review and durable delivery proof."""

import secrets
from datetime import datetime

from veil.core.facts import stable_hash
from veil.life import life_metrics as m


def enabled(settings):
    return settings['care'] and 'sleep' in settings['enabled'] and not settings['paused']


def manage(root, args, now):
    if not (root / 'phone-activity.json').is_file():
        raise ValueError('手机尚未配对')
    action = args.get('op') if args.get('action') == 'care' else args.get('action')
    with m.database(root, write=True) as db:
        s = m.prefs(db)
        rule = m.get(db, 'care') or {}
        if action == 'list':
            return status(db, s, rule, now)
        if action in ('create', 'update'):
            if not enabled(s):
                raise ValueError('请先在手机足迹中允许睡眠长期统计和主动关心')
            if action == 'create' and rule.get('nights') and not rule.get('cancelled'):
                raise ValueError('已有约定，请先查看再更新')
            goal = args.get('goal_minutes', rule.get('goal_minutes'))
            nights = args.get('nights', rule.get('nights'))
            clock = args.get('time', rule.get('time', '09:00'))
            if type(goal) is not int or not 1 <= goal <= 1440 or type(nights) is not int or not 1 <= nights <= 31:
                raise ValueError('需要睡眠目标分钟数及连续晚数（1–31）')
            if not isinstance(clock, str) or datetime.strptime(clock, '%H:%M').strftime('%H:%M') != clock:
                raise ValueError('时间请用 HH:MM')
            today = str(now.date())
            if goal != rule.get('goal_minutes') or rule.get('cancelled'):
                s['goals'] = [g for g in s.get('goals', []) if g['since'] != today] + [
                    dict(since=today, seconds=goal * 60)
                ]
                m.save(db, 'prefs', s)
            if any((rule.get('cancelled'), goal != rule.get('goal_minutes'), nights != rule.get('nights'))):
                review = rule.get('review')
                rule = dict(since=today, nights=nights, goal_minutes=goal)
                if review:
                    rule['review'] = review
            elif clock != rule.get('time') and rule.get('pending', {}).get('reason') == 'short_sleep':
                rule.pop('episode', None)
                rule.pop('pending')
            rule['time'] = clock
            rule.pop('paused', None)
        elif action == 'followup':
            state = args.get('followup_status')
            if state == 'snoozed':
                until = m.instant(args.get('snoozed_until'))
                if until <= now or not enabled(s):
                    raise ValueError('需要未来复查时间和手机关心授权')
                if not rule or rule.get('cancelled'):
                    rule = dict(since=str(now.date()))
                rule['review'] = until.isoformat()
                rule.pop('notified', None)
                rule.pop('pending', None)
            elif not rule or rule.get('cancelled'):
                raise ValueError('没有有效约定')
            elif state == 'cancelled':
                rule = {'cancelled': True}
                if s.get('goals'):
                    s['goals'].append(dict(since=str(now.date()), seconds=None))
                    m.save(db, 'prefs', s)
            elif state == 'completed':
                rule.pop('review', None)
                rule.pop('notified', None)
                rule.pop('pending', None)
                rule['acknowledged'] = now.isoformat()
            elif state in ('paused', 'active'):
                rule['paused'] = state == 'paused'
            else:
                raise ValueError('可选 snoozed, completed, paused, active 或 cancelled')
        else:
            raise ValueError('不支持的操作')
        m.save(db, 'care', rule)
        return status(db, s, rule, now)


def status(db, s, rule, now):
    result = dict(rule)
    result['enabled'] = enabled(s)
    if rule.get('nights') and not rule.get('cancelled'):
        result['streak'] = _current_streak(db, s, rule, now.date())
        result['window'] = '约定时间后的正常自主活动中处理，未发送时保留'
    return result


def info(root, now):
    with m.database(root) as db:
        settings = m.prefs(db)
        return dict(
            settings=settings,
            rule=status(db, settings, m.get(db, 'care') or {}, now),
        )


def _current_streak(db, settings, rule, today):
    since = m.day_of(rule['since'])
    end = m.sleep_end(db, today)
    total = 0
    while end >= since:
        start = max(since, end - 30 * m.DAY)
        count = m.streak(m.records(db, 'sleep', start, end, settings), end, settings)
        total += count
        if count < (end - start).days + 1:
            break
        end = start - m.DAY
    return total


def pairing_changed(db):
    """A new phone keeps the agreement, never the authority to deliver an old draft."""
    rule = m.get(db, 'care')
    if rule and rule.get('pending'):
        rule['pending']['ref'] = secrets.token_hex(10)
        m.save(db, 'care', rule)


def delete_sleep(db, day):
    seen = m.get(db, 'sleep_seen') or {}
    seen.pop(day, None)
    m.save(db, 'sleep_seen', seen if day else None)
    if not day:
        m.save(db, 'care', None)
        settings = m.prefs(db)
        settings.pop('goals', None)
        m.save(db, 'prefs', settings)


def evaluate(db, now):
    """Only active, current evidence can authorize a message. A notice is not a review."""
    s = m.prefs(db)
    rule = m.get(db, 'care')
    if not enabled(s) or not rule or rule.get('paused') or rule.get('cancelled'):
        return None
    today = now.date()
    last = m.sleep_end(db, today)
    nights = rule.get('nights', 0)
    before = dict(rule)
    anchor = m.day_of(rule.get('episode', str(last)))
    start = min(last - 13 * m.DAY, anchor - (nights - 1) * m.DAY)
    rows = m.records(db, 'sleep', start, today, s)
    pending = rule.get('pending')
    if nights:
        # A recovery or gap inside a catch-up batch starts a new episode.
        count = min(m.streak(rows, last, s), (last - m.day_of(rule['since'])).days + 1)
        provisional = last > anchor and not rows.get(str(last), {}).get('complete') and last == anchor + m.DAY
        if provisional and pending and pending['reason'] == 'short_sleep':
            rule.pop('pending')
            rule.pop('episode', None)
            pending = None
        if 'episode' in rule and not provisional and (count < nights or count < (last - anchor).days + nights):
            rule.pop('episode')
            rule.pop('acknowledged', None)
            if pending and pending['reason'] == 'short_sleep':
                rule.pop('pending')
                pending = None
            if rule.get('last', {}).get('reason') == 'short_sleep' and m.streak(rows, anchor, s) < nights:
                rule['last'] = {**rule['last'], 'revised': True}
        if count >= nights:
            if 'episode' not in rule and not rule.get('review'):
                opening = datetime.combine(today, datetime.strptime(rule['time'], '%H:%M').time(), now.tzinfo)
                pending = dict(day=str(last), reason='short_sleep', due=max(opening, now).isoformat())
                rule.pop('acknowledged', None)
            rule['episode'] = str(last)
    if rule.get('review') and m.instant(rule['review']) <= now:
        target = m.instant(rule['review']).astimezone().date()
        ready = last >= target and bool(rows.get(str(last), {}).get('complete'))
        if ready or not rule.get('notified'):
            pending = dict(day=str(target), reason='review', due=rule['review'], waiting=not ready)
        else:
            pending = None
            rule.pop('pending', None)
    if pending:
        prior = rule.get('pending', {})
        # A scheduled re-read with identical facts must not invalidate a queued message.
        for row in rows.values():
            row.pop('observed_at', None)
        version = stable_hash([pending['reason'], pending['day'], rows])
        ref = prior.get('ref') if prior.get('version') in (None, version) else None
        rule['pending'] = pending = {**pending, 'version': version, 'ref': ref or secrets.token_hex(10)}
    if before != rule:
        m.save(db, 'care', rule)
    return pending if pending and m.instant(pending['due']) <= now else None


def wake_hint(root, now, chat=None):
    if not (root / m.DB_NAME).is_file() or not (root / 'phone-activity.json').is_file():
        return ''
    with m.database(root, write=True) as db:
        s = m.prefs(db)
        if not enabled(s):
            return ''
        due = _current(db, chat, now)
        rule = m.get(db, 'care') or {}
        if rule.get('paused'):
            return ''
        end = m.sleep_end(db, now.date())
        rows = m.records(db, 'sleep', end - 6 * m.DAY, end, s)
        # Ignore repeat syncs and dates that simply fell out of the window.
        seen = m.get(db, 'sleep_seen') or {}
        current = {
            d: stable_hash([r.get(k) for k in ('start', 'end', 'seconds', 'stages')])
            for d, r in rows.items()
            if r['complete']
        }
        changed = [day for day in current if seen.get(day) != current[day]]
        if due:
            state = 'waiting for sleep data' if due.get('waiting') else 'data available'
            if rule.get('notified'):
                state += ', reminder already sent'
            hint = f'Sleep commitment due ({due["reason"]}, {due["day"]}, {state}). care_ref={due["ref"]}'
        elif changed:
            hint = f'Sleep log updated: {", ".join(changed)}.'
            if until := rule.get('review') or rule.get('pending', {}).get('due'):
                hint += f' Agreed follow-up: {until}.'
        else:
            return ''
        if changed and chat is not None and chat.bg is not None:
            chat.bg.sleep_offer = (hint, current)
        return hint


def confirm_sleep_update(root, offer, messages):
    hint, current = offer
    if any(hint in str(msg.get('content', '')) for msg in messages if msg.get('role') == 'user'):
        with m.database(root, write=True) as db:
            if enabled(m.prefs(db)):
                m.save(db, 'sleep_seen', current)


def _receipt(db, rule, event_id, now):
    pending = rule.pop('pending')
    rule['last'] = dict(
        ref=pending['ref'], reason=pending['reason'], at=now.isoformat(), message_id=event_id, via='chat'
    )
    if pending.get('waiting'):
        rule['notified'] = True
    else:
        rule.pop('review', None)
        rule.pop('notified', None)
    m.save(db, 'care', rule)


def _allowed(chat, now):
    controller = chat.autonomy_controller
    return controller is not None and controller.can_deliver_care(now)


def _current(db, chat, now):
    rule = m.get(db, 'care') or {}
    pending = rule.get('pending')
    if not pending or chat is None:
        return evaluate(db, now)
    # A crash may have committed chat.jsonl just before the SQLite transaction.
    for row in reversed(chat.store.read_incremental(chat.path)):
        if (
            row.get('care_ref') == pending['ref']
            and row.get('role') == 'assistant'
            and not row.get('delivery_rejected')
        ):
            _receipt(db, rule, row['message_id'], now)
            break
    return evaluate(db, now)


def save_bubble(chat, event, save):
    root = chat.store.root / chat.cfg.id
    now = datetime.now().astimezone()
    if (root / m.DB_NAME).is_file() and (root / 'phone-activity.json').is_file() and _allowed(chat, now):
        with m.database(root, write=True) as db:
            pending = _current(db, chat, now)
            if pending and pending['ref'] == event['care_ref']:
                projected = save(chat, event)
                if not event.get('delivery_rejected'):
                    _receipt(db, m.get(db, 'care'), event['message_id'], now)
                return projected
    event['delivery_rejected'] = 'care_no_longer_due'
    return True
