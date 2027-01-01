"""One sleep agreement per role, with an independent next review and durable delivery proof."""

import secrets
from datetime import datetime
from itertools import chain
from statistics import mean

from veil.core.facts import stable_hash
from veil.life import life_metrics as m


def enabled(settings):
    return settings['care'] and 'sleep' in settings['enabled'] and not settings['paused']


def manage(root, args, now):
    action = args.get('op') if args.get('action') == 'care' else args.get('action')
    with m.database(root, write=True) as db:
        if not m.binding(db):
            raise ValueError('手机尚未配对')
        s = m.prefs(db)
        rule = m.get(db, 'care') or {}
        if action in ('create', 'update'):
            if not enabled(s):
                raise ValueError('请先在手机足迹中允许睡眠长期统计和主动关心')
            if action == 'create' and rule.get('nights'):
                raise ValueError('已有约定，请先查看再更新')
            goal = args.get('goal_minutes', rule.get('goal_minutes'))
            nights = args.get('nights', rule.get('nights'))
            clock = args.get('time', rule.get('time', '09:00'))
            if type(goal) is not int or not 1 <= goal <= 1440 or type(nights) is not int or nights < 1:
                raise ValueError('需要睡眠目标分钟数及正整数连续晚数')
            if not isinstance(clock, str) or datetime.strptime(clock, '%H:%M').strftime('%H:%M') != clock:
                raise ValueError('时间请用 HH:MM')
            today = str(now.date())
            if goal != rule.get('goal_minutes'):
                s['goals'] = [g for g in s.get('goals', []) if g['since'] != today] + [
                    dict(since=today, seconds=goal * 60)
                ]
                m.save(db, 'prefs', s)
            if goal != rule.get('goal_minutes') or nights != rule.get('nights'):
                # Editing the streak must not reset an independent review or its waiting receipt.
                reviews = [v for v in rule.get('due_items', []) if v['reason'] == 'review']
                rule = {k: rule[k] for k in ('review', 'notified', 'last', 'paused') if k in rule}
                rule.update(since=today, nights=nights, goal_minutes=goal, due_items=reviews)
            elif clock != rule.get('time') and rule.get('short_due') and not rule.get('deferred'):
                rule['short_due'] = datetime.combine(
                    now.date(), datetime.strptime(clock, '%H:%M').time(), now.tzinfo
                ).isoformat()
            rule['time'] = clock
        elif action == 'followup':
            state, target = args.get('followup_status'), args.get('care_id')
            if state in ('snoozed', 'dismiss'):
                rule = evaluate(db, now)
                choices = [v for v in rule.get('due_items', []) if not target or target == v['id']]
                if len(choices) != 1:
                    raise ValueError('请查看约定并用 care_id 指定当前的 due_items.id')
                item = choices[0]
            if state in ('scheduled', 'snoozed'):
                until = m.instant(args.get('snoozed_until'))
                if until <= now or not enabled(s):
                    raise ValueError('需要未来复查时间和手机关心授权')
                if not rule or rule.get('cancelled'):
                    rule = dict(since=str(now.date()))
                if state == 'snoozed' and item['reason'] == 'short_sleep':
                    rule.update(short_due=until.isoformat(), deferred=True)
                else:
                    rule['review'] = until.isoformat()
                    rule.pop('notified', None)
            elif not rule or rule.get('cancelled'):
                raise ValueError('没有有效约定')
            elif state == 'cancelled':
                rule = {'cancelled': True}
                if s.get('goals'):
                    s['goals'].append(dict(since=str(now.date()), seconds=None))
                    m.save(db, 'prefs', s)
            elif state == 'completed':
                if not target or target != rule.get('last', {}).get('message_id'):
                    raise ValueError('请先查看并指定已送达提醒的 message_id')
                rule['last']['acknowledged'] = now.isoformat()
            elif state == 'dismiss' and args.get('action') == 'care' and target:
                _finish(rule, item)
            elif state in ('paused', 'active'):
                rule['paused'] = state == 'paused'
                if rule['paused']:
                    rule.pop('due_items', None)
            else:
                raise ValueError('可选 scheduled, snoozed, completed, paused, active 或 cancelled')
        elif action != 'list':
            raise ValueError('不支持的操作')
        if action != 'list':
            m.save(db, 'care', rule)
        return status(db, s, now)


def status(db, s, now):
    rule = evaluate(db, now)
    result = dict(rule, enabled=enabled(s))
    if not result['enabled'] or rule.get('paused'):
        result.pop('short_due', None)
    if rule.get('nights'):
        end = m.sleep_end(db, now.date())
        result['streak'] = m.streak(m.records(db, 'sleep', rule['since'], end, s), end, s)
        result['window'] = '约定时间后的正常自主活动中处理，未发送时保留'
    return result


def review_ref(db, now, current):
    rule = evaluate(db, now)
    for item in rule.get('due_items', []):
        if item.get('latest') and current['start'] <= item['latest'] <= current['end']:
            if not item['ref']:
                item['ref'] = secrets.token_hex(10)
                m.save(db, 'care', rule)
            return item['ref']


def delete_sleep(db, settings, day):
    seen = m.get(db, 'sleep_seen') or {}
    seen.pop(day, None)
    m.save(db, 'sleep_seen', seen if day else None)
    if not day:
        m.save(db, 'care', None)
        settings['care'] = False
        settings.pop('goals', None)


def _recover(db, rule, chat):
    ledger, extra = chat.store.incremental_state(chat.path)
    if not ledger:
        return
    refs = {v['ref'] for v in rule['due_items'] if v['ref']}
    previous, cursor = ledger.get('care_checked', (None, 0))
    rows = ledger['rows']
    for event in chain(rows[cursor:] if previous == refs else rows, extra):
        if (event.get('role') == 'assistant' and not event.get('delivery_rejected')
                and refs.intersection(event.get('care_refs', ()))):
            _receipt(db, rule, event)
    ledger['care_checked'] = refs, len(rows)


def version(row):
    return stable_hash({k: v for k, v in row.items() if k != 'observed_at'})


def evaluate(db, now, chat=None):
    rule = m.get(db, 'care') or {}
    if not rule or rule.get('cancelled'):
        return rule
    settings = m.prefs(db)
    if not enabled(settings) or rule.get('paused'):
        rule.pop('due_items', None)
        return rule
    if chat is not None and rule.get('due_items'):
        _recover(db, rule, chat)

    today = now.date()
    # Reading with a slightly earlier clock must not retract an already issued reminder.
    issued = {v['due'] for v in rule.get('due_items', [])}

    def due(stamp):
        return stamp and (stamp in issued or m.instant(stamp) <= now)

    before = dict(rule)
    if nights := rule.get('nights'):
        last = m.sleep_end(db, today)
        anchor = m.day_of(rule.get('episode', str(last)))

        def evidence(end):
            if (end - m.day_of(rule['since'])).days + 1 < nights:
                return []
            first = end - (nights - 1) * m.DAY
            rows = list(m.records(db, 'sleep', first, end, settings))
            return rows if m.streak(rows, end, settings) == nights else []

        original = evidence(anchor)
        recovered = anchor < last and m.find_complete(
            db, 'sleep', anchor + m.DAY, last, settings, goal=rule['goal_minutes'] * 60
        )
        # Missing days break an acknowledged streak but cannot settle an unspoken promise.
        separate = False
        if anchor < last and not rule.get('short_due'):
            count = m.streak(m.records(db, 'sleep', anchor, last, settings), last, settings)
            separate = 0 < count <= (last - anchor).days
        if 'episode' in rule and (not original or recovered or separate):
            rule.pop('episode')
            rule.pop('short_due', None)
            rule.pop('deferred', None)
            if not original and 'short_sleep' in rule.get('last', {}).get('reasons', []):
                rule['last'] = {**rule['last'], 'revised': True}
        if not rule.get('short_due'):
            if last != anchor:
                original = evidence(last)
            if original:
                if 'episode' not in rule:
                    opening = datetime.combine(today, datetime.strptime(rule['time'], '%H:%M').time(), now.tzinfo)
                    rule['short_due'] = max(opening, now).isoformat()
                rule['episode'] = str(last)
    prior = {v['reason']: v for v in rule.pop('due_items', [])}
    items = []

    def add(reason, day, deadline, evidence, **extra):
        facts = dict(day=day, reason=reason, due=deadline, **extra)
        old = prior.get(reason, {})
        digest = stable_hash([facts, evidence])
        if old.get('digest') == digest:
            items.append(old)
        else:
            key = secrets.token_hex(10)
            items.append(dict(facts, digest=digest, id=key, ref=None if extra.get('latest') else key))

    deadline = rule.get('short_due')
    if due(deadline):
        add('short_sleep', rule['episode'], deadline, [version(r) for r in original])
    review = rule.get('review')
    if due(review):
        target = m.instant(review).astimezone().date()
        latest = m.find_complete(db, 'sleep', target, today, settings)
        if latest or not rule.get('notified'):
            add('review', str(target), review, latest and version(latest), latest=latest and latest['day'], waiting=not latest)
    if items:
        rule['due_items'] = sorted(items, key=lambda item: m.instant(item['due']))
    if before != rule:
        m.save(db, 'care', rule)
    return rule


def _comparison(rows, end):
    first, _, before, until = m.period_bounds({}, end)

    def average(start, stop):
        week = [r['seconds'] for r in rows if str(start) <= r['day'] <= str(stop)]
        return f'{round(mean(week) / 60)} min ({len(week)}/7)' if week else 'no data'

    last = rows[0]
    wakes = f', {last["awakenings"]} awakenings' if 'awakenings' in last else ''
    return (
        f'Latest {last["day"]}: {round(last["seconds"] / 60)} min{wakes}. '
        f'7 days to {end}: {average(first, end)}, prior 7: {average(before, until)}.'
    )


def wake_hint(root, now, chat=None, *, due_only=False):
    if not (root / m.DB_NAME).is_file():
        return ''
    with m.database(root, write=True) as db:
        settings = m.prefs(db)
        if not enabled(settings) or not m.binding(db):
            return ''
        rule = evaluate(db, now, chat)
        items = rule.get('due_items', [])
        if due_only and not items:
            return ''
        end = m.sleep_end(db, now.date())
        rows = [r for r in m.records(db, 'sleep', end - 13 * m.DAY, end, settings) if r['complete']]
        current = {r['day']: version(r) for r in rows if r['day'] >= str(end - 6 * m.DAY)}
        seen = m.get(db, 'sleep_seen') or {}
        changed = [day for day in current if seen.get(day) != current[day]]
        hint = f'Sleep log updated: {", ".join(changed)}.' if changed else ''
        if current and (changed or items):
            hint = (hint + ' ' + _comparison(rows, end)).strip()
        for due in reversed(items):
            state = 'waiting for sleep data' if due.get('waiting') else 'data available'
            if due['reason'] == 'short_sleep':
                state = f'latest complete night: {max(current)}' if current else 'no recent sleep data'
            if due['reason'] == 'review' and rule.get('notified'):
                state += ', reminder already sent'
            if due.get('latest'):
                receipt = f'check_phone sleep summary covering {due["latest"]} returns care_ref for this review.'
            else:
                receipt = f'care_ref={due["ref"]}'
            hint = f'Sleep commitment due ({due["reason"]}, {due["day"]}, {state}). {receipt} {hint}'.rstrip()
        until = rule.get('review') or rule.get('short_due')
        if until and not items and changed and not rule.get('paused'):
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


def _finish(rule, item):
    rule['due_items'].remove(item)
    if item['reason'] == 'short_sleep':
        rule.pop('short_due', None)
        rule.pop('deferred', None)
    else:
        rule.pop('review', None)
        rule.pop('notified', None)


def _receipt(db, rule, event):
    sent = [v for v in rule['due_items'] if v['ref'] in event['care_refs']]
    rule['last'] = dict(at=event['time'], message_id=event['message_id'], reasons=[v['reason'] for v in sent])
    for item in sent:
        if item.get('waiting'):
            rule['due_items'].remove(item)
            rule['notified'] = True
        else:
            _finish(rule, item)
    m.save(db, 'care', rule)


def save_bubble(chat, event, save):
    root = chat.store.root / chat.cfg.id
    now = datetime.now().astimezone()
    controller = chat.autonomy_controller
    if controller and controller.can_deliver_care(now) and (root / m.DB_NAME).is_file():
        with m.database(root, write=True) as db:
            rule = evaluate(db, now, chat)
            if m.binding(db) and set(event['care_refs']) <= {item['ref'] for item in rule.get('due_items', [])}:
                projected = save(chat, event)
                if not event.get('delivery_rejected'):
                    _receipt(db, rule, event)
                return projected
    event['delivery_rejected'] = 'care_no_longer_due'
    return True
