"""One sleep agreement per role, with an independent next review and durable delivery proof."""

import secrets
from datetime import datetime

from veil.core.facts import stable_hash
from veil.life import life_metrics as m


def enabled(settings):
    return settings['care'] and 'sleep' in settings['enabled'] and not settings['paused']


def _agreement(db):
    rule = m.get(db, 'care') or {}
    pending = rule.get('pending')
    # Existing agreements stored the deadline only on the current delivery.
    if pending and pending['reason'] == 'short_sleep' and 'short_due' not in rule:
        rule.update(episode=pending['day'], short_due=pending['due'])
    return rule


def manage(root, args, now):
    if not (root / 'phone-activity.json').is_file():
        raise ValueError('手机尚未配对')
    action = args.get('op') if args.get('action') == 'care' else args.get('action')
    with m.database(root, write=action != 'list') as db:
        s = m.prefs(db)
        rule = _agreement(db)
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
            elif clock != rule.get('time') and rule.get('short_due'):
                rule['short_due'] = datetime.combine(
                    now.date(), datetime.strptime(clock, '%H:%M').time(), now.tzinfo
                ).isoformat()
            rule['time'] = clock
            rule.pop('paused', None)
        elif action == 'followup':
            state = args.get('followup_status')
            if state in ('scheduled', 'snoozed'):
                until = m.instant(args.get('snoozed_until'))
                if until <= now or not enabled(s):
                    raise ValueError('需要未来复查时间和手机关心授权')
                if not rule or rule.get('cancelled'):
                    rule = dict(since=str(now.date()))
                # “Later” refers to this reminder, not a separately booked future review.
                current = rule.get('pending') or rule.get('last', {})
                if state == 'snoozed' and current.get('reason') == 'short_sleep' and rule.get('episode') and (
                    rule.get('short_due') or rule.get('review')
                ):
                    rule['short_due'] = until.isoformat()
                    rule.pop('pending', None)
                    rule.pop('acknowledged', None)
                else:
                    rule['review'] = until.isoformat()
                    rule.pop('notified', None)
                    if rule.get('pending', {}).get('reason') == 'review':
                        rule.pop('pending')
            elif not rule or rule.get('cancelled'):
                raise ValueError('没有有效约定')
            elif state == 'cancelled':
                rule = {'cancelled': True}
                if s.get('goals'):
                    s['goals'].append(dict(since=str(now.date()), seconds=None))
                    m.save(db, 'prefs', s)
            elif state == 'completed':
                pending = rule.pop('pending', None)
                if not pending and not rule.get('last'):
                    raise ValueError('目前没有可确认的提醒')
                if pending and pending['reason'] == 'review':
                    rule.pop('review', None)
                    rule.pop('notified', None)
                elif pending:
                    rule.pop('short_due', None)
                rule['acknowledged'] = now.isoformat()
            elif state in ('paused', 'active'):
                rule['paused'] = state == 'paused'
            else:
                raise ValueError('可选 snoozed, completed, paused, active 或 cancelled')
        else:
            raise ValueError('不支持的操作')
        m.save(db, 'care', rule)
        if enabled(s) and not rule.get('cancelled') and not rule.get('paused'):
            rule = evaluate(db, now)[0] or rule
        return status(db, s, rule, now)


def status(db, s, rule, now):
    result = dict(rule)
    result['enabled'] = enabled(s)
    if rule.get('nights') and not rule.get('cancelled'):
        end = m.sleep_end(db, now.date())
        result['streak'] = m.streak(m.records(db, 'sleep', rule['since'], end, s), end, s)
        result['window'] = '约定时间后的正常自主活动中处理，未发送时保留'
    return result


def info(root, now, query=None):
    """Read the screen's settings, agreement and selected period from the same snapshot."""
    with m.database(root) as db:
        settings = m.prefs(db)
        result = m.report(db, settings, query, now.date(), mobile=True) if query else {}
        result['settings'] = settings
        if not query or result['metric'] == 'sleep':
            result['rule'] = status(db, settings, m.get(db, 'care') or {}, now)
        return result


def pairing_changed(db):
    """A new phone keeps the agreement, never the authority to deliver an old draft."""
    rule = m.get(db, 'care')
    if rule and rule.get('pending', {}).get('ref'):
        rule['pending']['ref'] = secrets.token_hex(10)
        m.save(db, 'care', rule)


def delete_sleep(db, settings, day):
    seen = m.get(db, 'sleep_seen') or {}
    seen.pop(day, None)
    m.save(db, 'sleep_seen', seen if day else None)
    if not day:
        m.save(db, 'care', None)
        settings['care'] = False
        settings.pop('goals', None)


def evaluate(db, now, chat=None):
    """Use the same records for the open promise and the update visible at the next wake."""
    settings = m.prefs(db)
    if not enabled(settings):
        return {}, None, {}, []
    rule = _agreement(db)
    pending = rule.get('pending')
    if pending and pending.get('ref') and chat is not None:
        # The chat append may have succeeded just before a crash.
        for row in reversed(chat.store.read_incremental(chat.path)):
            if (
                row.get('care_ref') == pending['ref']
                and row.get('role') == 'assistant'
                and not row.get('delivery_rejected')
            ):
                _receipt(db, rule, row['message_id'], now)
                pending = None
                break

    today = now.date()
    last = m.sleep_end(db, today)
    nights = rule.get('nights', 0)
    # The original unsent promise has its own evidence, even if the streak continued.
    anchor = m.day_of(rule.get('episode', str(last)))
    start = min(last - 13 * m.DAY, anchor - (nights - 1) * m.DAY)
    review = m.instant(rule['review']) if rule.get('review') else None
    target = review.astimezone().date() if review and review <= now else None
    if target:
        start = min(start, target)
    rows = list(m.records(db, 'sleep', start, today, settings))
    # Re-uploads change observed_at, not the facts Peter can use.
    versions = {
        r['day']: stable_hash({k: v for k, v in r.items() if k != 'observed_at'}) for r in rows if r['complete']
    }
    since = str(last - 6 * m.DAY)
    recent = {day: version for day, version in versions.items() if day >= since}
    if not rule or rule.get('paused') or rule.get('cancelled'):
        return rule, None, recent, rows

    before = dict(rule)
    if nights:
        # Missing days break a streak, but do not settle an unspoken promise.
        count = min(m.streak(rows, last, settings), (last - m.day_of(rule['since'])).days + 1)
        revised = m.streak(rows, anchor, settings) < nights
        recovered = any(
            row['day'] > str(anchor) and row['complete'] and row['seconds'] >= rule['goal_minutes'] * 60 for row in rows
        )
        # A gap is not recovery. An acknowledgement belongs only to its own continuous run.
        separate = not rule.get('short_due') and (last - anchor).days >= count > 0
        if 'episode' in rule and (revised or recovered or separate):
            rule.pop('episode')
            rule.pop('acknowledged', None)
            rule.pop('short_due', None)
            if revised and rule.get('last', {}).get('reason') == 'short_sleep':
                rule['last'] = {**rule['last'], 'revised': True}
        if count >= nights and not rule.get('short_due'):
            if 'episode' not in rule:
                opening = datetime.combine(today, datetime.strptime(rule['time'], '%H:%M').time(), now.tzinfo)
                rule['short_due'] = max(opening, now).isoformat()
                rule.pop('acknowledged', None)
            rule['episode'] = str(last)
    # Independent deadlines share one delivery slot. Keep the other deadline for the next wake.
    prior = rule.pop('pending', {})
    pending = None
    deadline = rule.get('short_due')
    if deadline and m.instant(deadline) <= now:
        pending = dict(day=rule['episode'], reason='short_sleep', due=deadline)
    if target and (not pending or review <= m.instant(pending['due'])):
        latest = max((day for day in versions if day >= str(target)), default=None)
        if latest or not rule.get('notified'):
            pending = dict(day=str(target), reason='review', due=rule['review'], latest=latest, waiting=not latest)
    if pending:
        version = stable_hash([pending, versions])
        ref = prior.get('ref') if prior.get('version') == version else None
        if pending['reason'] != 'review' or pending['waiting']:
            ref = ref or secrets.token_hex(10)
        rule['pending'] = pending = {**pending, 'version': version, 'ref': ref}
    if before != rule:
        m.save(db, 'care', rule)
    return rule, pending, recent, rows


def review_summary(root, args, now):
    """A review receipt can only come from reading a period containing the latest complete night."""
    with m.database(root, write=True) as db:
        out = m.report(db, m.prefs(db), args, now.date(), mobile=False)
        current = out['current']
        rule, due, _, _ = evaluate(db, now)
        if due and due.get('latest') and current['start'] <= due['latest'] <= current['end']:
            if not due['ref']:
                due['ref'] = secrets.token_hex(10)
                m.save(db, 'care', rule)
            out['care_ref'] = due['ref']
        return out


def _comparison(rows, end):
    first, _, before, until = m.period_bounds({}, end)

    def average(start, stop):
        week = [r for r in rows if str(start) <= r['day'] <= str(stop)]
        stats = m.aggregate(week, 'sleep', start, stop, {})
        return f'{round(stats["mean_seconds"] / 60)} min ({stats["valid"]}/7)' if stats['valid'] else 'no data'

    last = next(r for r in rows if r['complete'])
    wakes = f', {last["awakenings"]} awakenings' if 'awakenings' in last else ''
    return (
        f'Latest {last["day"]}: {round(last["seconds"] / 60)} min{wakes}. '
        f'7 days to {end}: {average(first, end)}, prior 7: {average(before, until)}.'
    )


def wake_hint(root, now, chat=None, *, due_only=False):
    if not (root / m.DB_NAME).is_file() or not (root / 'phone-activity.json').is_file():
        return ''
    with m.database(root, write=True) as db:
        rule, due, current, rows = evaluate(db, now, chat)
        if not due and (due_only or not current):
            return ''
        seen = m.get(db, 'sleep_seen') or {}
        changed = [day for day in current if seen.get(day) != current[day]]
        hint = f'Sleep log updated: {", ".join(changed)}.' if changed else ''
        if current and (changed or due):
            hint = (hint + ' ' + _comparison(rows, m.sleep_end(db, now.date()))).strip()
        if due:
            state = 'waiting for sleep data' if due.get('waiting') else 'data available'
            if due['reason'] == 'short_sleep':
                state = f'latest complete night: {max(current)}' if current else 'no recent sleep data'
            if rule.get('notified'):
                state += ', reminder already sent'
            if due.get('latest'):
                receipt = f'check_phone sleep summary covering {due["latest"]} returns care_ref for this review.'
            else:
                receipt = f'care_ref={due["ref"]}'
            hint = f'Sleep commitment due ({due["reason"]}, {due["day"]}, {state}). {receipt} {hint}'.rstrip()
        elif changed and not rule.get('paused'):
            if until := rule.get('review') or rule.get('short_due'):
                hint += f' Agreed follow-up: {until}.'
        if changed and not due_only and chat is not None and chat.bg is not None:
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
    elif pending['reason'] == 'short_sleep':
        rule.pop('short_due', None)
    else:
        rule.pop('review', None)
        rule.pop('notified', None)
    m.save(db, 'care', rule)


def save_bubble(chat, event, save):
    root = chat.store.root / chat.cfg.id
    now = datetime.now().astimezone()
    controller = chat.autonomy_controller
    if (
        controller
        and controller.can_deliver_care(now)
        and (root / m.DB_NAME).is_file()
        and (root / 'phone-activity.json').is_file()
    ):
        with m.database(root, write=True) as db:
            rule, pending, _, _ = evaluate(db, now, chat)
            if pending and pending['ref'] == event['care_ref']:
                projected = save(chat, event)
                if not event.get('delivery_rejected'):
                    _receipt(db, rule, event['message_id'], now)
                return projected
    event['delivery_rejected'] = 'care_no_longer_due'
    return True
