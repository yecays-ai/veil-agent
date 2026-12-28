"""One sleep agreement per role, with an independent next review and durable delivery proof."""

import secrets
from datetime import datetime, timedelta
from statistics import mean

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
        _, streak = _window(db, s, rule, now.date())
        result['streak'] = streak
        result['window'] = '从约定时间起交给正常自主活动，满一小时仍未发出则在允许时段发本地提醒'
    return result


def info(root, now):
    with m.database(root) as db:
        settings = m.prefs(db)
        return dict(
            settings=settings,
            rule=status(db, settings, m.get(db, 'care') or {}, now),
            last_sync=m.get(db, 'last_sync'),
            last_error=m.get(db, 'last_error'),
        )


def _window(db, s, rule, today):
    start = max(m.day_of(rule['since']), today - rule['nights'] * m.DAY)
    rows = m.records(db, 'sleep', start, today, s)
    latest = today if str(today) in rows else today - m.DAY
    count = 0
    for i in range(rule['nights']):
        row = rows.get(str(latest - i * m.DAY))
        if not row or not row['complete'] or row['seconds'] >= rule['goal_minutes'] * 60:
            break
        count += 1
    return latest, count


def evaluate(db, now):
    """Called under the same SQLite transaction as a correction or delivery decision."""
    s = m.prefs(db)
    rule = m.get(db, 'care')
    if not enabled(s) or not rule or rule.get('paused') or rule.get('cancelled'):
        return None
    before = dict(rule)
    today = now.date()
    if rule.get('nights'):
        last, count = _window(db, s, rule, today)
        # Check intervening recovery before evaluating the end of a backfill batch.
        if rule.get('episode'):
            anchor = m.day_of(rule['episode'])
            recent = m.records(db, 'sleep', anchor - (rule['nights'] - 1) * m.DAY, today, s)
            invalid = any(not recent.get(str(anchor - i * m.DAY), {}).get('complete') for i in range(rule['nights']))
            recovered = any(r['complete'] and r['seconds'] >= rule['goal_minutes'] * 60 for r in recent.values())
            if invalid or recovered:
                if rule.get('last', {}).get('reason') == 'short_sleep' and (
                    invalid
                    or any(
                        d <= str(anchor) and r['complete'] and r['seconds'] >= rule['goal_minutes'] * 60
                        for d, r in recent.items()
                    )
                ):
                    rule['last'] = {**rule['last'], 'revised': True}
                rule.pop('episode')
                rule.pop('acknowledged', None)
                if rule.get('pending', {}).get('reason') == 'short_sleep':
                    rule.pop('pending')
        if count == rule['nights']:
            opening = datetime.combine(today, datetime.strptime(rule['time'], '%H:%M').time(), now.tzinfo)
            if not rule.get('episode') and not rule.get('review'):
                rule.pop('acknowledged', None)
                rule['pending'] = dict(
                    ref=secrets.token_hex(10), day=str(last), reason='short_sleep', due=max(opening, now).isoformat()
                )
            rule['episode'] = str(last)
    if rule.get('review') and m.instant(rule['review']) <= now and not rule.get('pending'):
        rule['pending'] = dict(ref=secrets.token_hex(10), day=str(today), reason='review', due=rule['review'])
    if before != rule:
        m.save(db, 'care', rule)
    pending = rule.get('pending')
    if pending and m.instant(pending['due']) <= now:
        return pending
    return None


def wake_hint(root, now):
    if not (root / m.DB_NAME).is_file() or not (root / 'phone-activity.json').is_file():
        return ''
    with m.database(root, write=True) as db:
        s = m.prefs(db)
        if not enabled(s):
            return ''
        if due := evaluate(db, now):
            return (
                f'Sleep commitment due ({due["reason"]}, {due["day"]}). Check current data, including gaps. '
                f'Use care_ref={due["ref"]} only on the bubble fulfilling this commitment.'
            )
        rule = m.get(db, 'care') or {}
        if rule.get('review') or rule.get('paused') or rule.get('episode'):
            return ''
        today = now.date()
        rows = m.records(db, 'sleep', today - 14 * m.DAY, today, s)
        last = today if rows.get(str(today), {}).get('complete') else today - m.DAY
        recent, prior = (
            [r for day, r in rows.items() if r['complete'] and str(stop - 6 * m.DAY) <= day <= str(stop)]
            for stop in (last, last - 7 * m.DAY)
        )
        if min(len(recent), len(prior)) < 5:
            return ''
        delta = mean(r['seconds'] for r in recent) - mean(r['seconds'] for r in prior)
        trend = 'shorter' if delta <= -1800 else 'longer' if delta >= 1800 else 'stable'
        a, b = ([r['awakenings'] for r in period if 'awakenings' in r] for period in (recent, prior))
        previous = m.get(db, 'trend') or {}
        frequent = mean(a) - mean(b) >= 1 if min(len(a), len(b)) >= 5 else previous.get('frequent', False)
        changes = []
        if previous.get('duration') != trend and (trend == 'shorter' or previous.get('duration') == 'shorter'):
            changes.append(trend + ' sleep duration')
        if frequent != previous.get('frequent', False):
            changes.append('more recorded awakenings' if frequent else 'recorded awakenings easing')
        current = dict(duration=trend, frequent=frequent)
        if current != previous:
            m.save(db, 'trend', current)
        if changes:
            return f'Sleep trend: {", ".join(changes)} in the seven days through {last} vs the previous week. Details available via check_phone.'
        return ''


def _receipt(db, rule, event_id, source, now):
    pending = rule.pop('pending')
    rule['last'] = dict(
        ref=pending['ref'], reason=pending['reason'], at=now.isoformat(), message_id=event_id, via=source
    )
    rule.pop('review', None)
    m.save(db, 'care', rule)


def _allowed(chat, now):
    from veil.chat.interactions import relationship_state
    from veil.core.model_settings import activity_paused

    controller = chat.autonomy_controller
    return (
        controller is not None
        and controller.activity.enabled()
        and not controller.in_quiet(now)
        and not activity_paused(chat.cfg, 'autonomy')
        and not relationship_state(chat)['user']['blocked']
    )


def _current(db, chat, now):
    pending = evaluate(db, now)
    if not pending:
        return None
    # A crash may have committed chat.jsonl just before the SQLite transaction.
    for row in reversed(chat.store.read_incremental(chat.path)):
        if (
            row.get('care_ref') == pending['ref']
            and row.get('role') == 'assistant'
            and not row.get('delivery_rejected')
        ):
            _receipt(db, m.get(db, 'care'), row['message_id'], 'chat', now)
            return None
    return pending


def save_bubble(chat, event, save):
    root = chat.store.root / chat.cfg.id
    now = datetime.now().astimezone()
    if (root / m.DB_NAME).is_file() and (root / 'phone-activity.json').is_file() and _allowed(chat, now):
        with m.database(root, write=True) as db:
            pending = _current(db, chat, now)
            if pending and pending['ref'] == event['care_ref']:
                projected = save(chat, event)
                if not event.get('delivery_rejected'):
                    _receipt(db, m.get(db, 'care'), event['message_id'], 'chat', now)
                return projected
    event['delivery_rejected'] = 'care_no_longer_due'
    return True


def poll(hub):
    chat = hub.chat
    root = chat.store.root / chat.cfg.id
    if not (root / m.DB_NAME).is_file() or not (root / 'phone-activity.json').is_file():
        return
    now = datetime.now().astimezone()
    stamp = ((root / m.DB_NAME).stat().st_mtime_ns, now.replace(second=0, microsecond=0))
    if getattr(hub, '_care_checked', None) == stamp:
        return
    hub._care_checked = stamp
    if not chat.user_notices or not _allowed(chat, now):
        return
    with m.database(root, write=True) as db:
        pending = _current(db, chat, now)
        if not pending or now < m.instant(pending['due']) + timedelta(hours=1):
            return
        if hub.is_user_composing() or hub.stopped or hub.stopping or not hub.input_coordinator.is_empty():
            return
        event_id = 'care-' + pending['ref']
        text = (
            '生活提醒 · 到了约定复查作息的时间，请查看足迹。'
            if pending['reason'] == 'review'
            else '生活提醒 · 最近的睡眠已达到你设置的提醒条件，请查看足迹。'
        )
        row = chat.user_notices.record_timeline(text, kind='life_care', event_id=event_id)
        _receipt(db, m.get(db, 'care'), event_id, 'system', now)
    if row:
        from veil.autonomy import phone_push

        eid = hub.push('system', row['content'], time=row['time'], message_id=event_id)
        phone_push.notify(chat.cfg, 'chat', store=chat.store, view=(hub, eid))
