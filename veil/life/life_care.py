"""One sleep agreement per role, with an independent next review and durable delivery proof."""

import secrets
from datetime import datetime
from itertools import chain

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
            state = args.get('followup_status')
            if state in ('scheduled', 'snoozed'):
                until = m.instant(args.get('snoozed_until'))
                if until <= now or not enabled(s):
                    raise ValueError('需要未来复查时间和手机关心授权')
                if not rule or rule.get('cancelled'):
                    rule = dict(since=str(now.date()))
                if state == 'snoozed':
                    rule, items, *_ = evaluate(db, now)
                    target = args.get('care_id')
                    choices = [v for v in items if (not target or v['id'] == target)
                               and args.get('version', v['version']) == v['version']]
                    if len(choices) != 1:
                        raise ValueError('请查看约定并用 care_id 指定要延期的 due_items.id')
                    if choices[0]['reason'] == 'short_sleep':
                        rule.update(short_due=until.isoformat(), deferred=True)
                    else:
                        state = 'scheduled'
                if state == 'scheduled':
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
                target = args.get('care_id')
                if not target or target != rule.get('last', {}).get('message_id'):
                    raise ValueError('请先查看并指定已送达提醒的 message_id')
                rule['last']['acknowledged'] = now.isoformat()
            elif state == 'dismiss' and args.get('action') == 'care':
                rule, items, *_ = evaluate(db, now)
                item = next((v for v in items if v['version'] == args.get('version')), None)
                if not item:
                    raise ValueError('提醒已变化，请刷新')
                _finish(rule, item)
            elif state in ('paused', 'active'):
                rule['paused'] = state == 'paused'
            else:
                raise ValueError('可选 scheduled, snoozed, completed, paused, active 或 cancelled')
        elif action != 'list':
            raise ValueError('不支持的操作')
        if action != 'list':
            m.save(db, 'care', rule)
        return status(db, s, rule, now)


def status(db, s, rule, now):
    if rule and enabled(s):
        rule = evaluate(db, now)[0]
    result = dict(rule, enabled=enabled(s))
    if not enabled(s) or rule.get('paused'):
        result.pop('due_items', None)
        result.pop('short_due', None)
    if rule.get('nights') and not rule.get('cancelled'):
        end = m.sleep_end(db, now.date())
        result['streak'] = m.streak(m.records(db, 'sleep', rule['since'], end, s), end, s)
        result['window'] = '约定时间后的正常自主活动中处理，未发送时保留'
    return result


def review_ref(db, now, current):
    rule, items, *_ = evaluate(db, now)
    for item in items:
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
    ids = {v['id'] for v in rule['due_items']}
    previous, cursor = ledger.get('care_checked', (None, 0))
    rows = ledger['rows']
    for event in chain(rows[cursor:] if previous == ids else rows, extra):
        if (event.get('role') == 'assistant' and not event.get('delivery_rejected')
                and ids.intersection(event.get('care_ids', ()))):
            _receipt(db, rule, event)
    if len(rule['due_items']) == len(ids):
        ledger['care_checked'] = ids, len(rows)


def evaluate(db, now, chat=None):
    """Use the same records for the open promise and the update visible at the next wake."""
    settings = m.prefs(db)
    if not enabled(settings):
        return {}, [], {}, []
    rule = m.get(db, 'care') or {}
    if chat is not None and rule.get('due_items'):
        _recover(db, rule, chat)

    today = now.date()
    last = m.sleep_end(db, today)
    nights = rule.get('nights', 0)
    # The original unsent promise has its own evidence, even if the streak continued.
    anchor = m.day_of(rule.get('episode', str(last)))
    start = last - (max(14, nights) - 1) * m.DAY
    # Reading with a slightly earlier clock must not retract an already issued reminder.
    issued = {v['due'] for v in rule.get('due_items', [])}

    def due(stamp):
        return stamp and (stamp in issued or m.instant(stamp) <= now)

    review = rule.get('review')
    target = m.instant(review).astimezone().date() if due(review) else None
    rows = list(m.records(db, 'sleep', start, today, settings))

    def version(row):
        return stable_hash({k: v for k, v in row.items() if k != 'observed_at'})

    since = str(last - 6 * m.DAY)
    recent = {r['day']: version(r) for r in rows if r['complete'] and r['day'] >= since}
    if not rule or rule.get('paused') or rule.get('cancelled'):
        return rule, [], recent, rows

    before = dict(rule)
    if nights:
        # Missing days break a streak, but do not settle an unspoken promise.
        count = min(m.streak(rows, last, settings), (last - m.day_of(rule['since'])).days + 1)
        first = anchor - (nights - 1) * m.DAY
        original = rows if first >= start else list(m.records(db, 'sleep', first, anchor, settings))
        revised = m.streak(original, anchor, settings) < nights
        recovered = anchor < last and m.find_complete(
            db, 'sleep', anchor + m.DAY, last, settings, goal=rule['goal_minutes'] * 60
        )
        # A gap is not recovery. An acknowledgement belongs only to its own continuous run.
        if not rule.get('short_due') and anchor < start and count == (last - start).days + 1:
            count += m.streak(m.records(db, 'sleep', anchor, start - m.DAY, settings), start - m.DAY, settings)
        separate = not rule.get('short_due') and (last - anchor).days >= count > 0
        if 'episode' in rule and (revised or recovered or separate):
            rule.pop('episode')
            rule.pop('short_due', None)
            rule.pop('deferred', None)
            if revised and 'short_sleep' in rule.get('last', {}).get('reasons', []):
                rule['last'] = {**rule['last'], 'revised': True}
        if count >= nights and not rule.get('short_due'):
            if 'episode' not in rule:
                opening = datetime.combine(today, datetime.strptime(rule['time'], '%H:%M').time(), now.tzinfo)
                rule['short_due'] = max(opening, now).isoformat()
            rule['episode'] = str(last)
    prior = {v['reason']: v for v in rule.pop('due_items', [])}
    items = []

    def add(reason, day, deadline, evidence, **extra):
        facts = dict(day=day, reason=reason, due=deadline, **extra)
        old = prior.get(reason, {})
        same = old.get('due') == deadline and old.get('waiting') == extra.get('waiting')
        identity = (same and old.get('id')) or secrets.token_hex(10)
        digest = stable_hash([identity, facts, evidence])
        ref = old.get('ref') if old.get('version') == digest else None
        if not extra.get('latest'):
            ref = ref or secrets.token_hex(10)
        items.append(dict(facts, version=digest, id=identity, ref=ref))

    deadline = rule.get('short_due')
    if due(deadline):
        evidence = original if rule['episode'] == str(anchor) else rows
        proof = [version(r) for r in evidence if r['day'] <= rule['episode']][:nights]
        add('short_sleep', rule['episode'], deadline, proof)
    if target:
        latest = next((r for r in rows if r['complete'] and r['day'] >= str(target)), None)
        if not latest and target < start:
            latest = m.find_complete(db, 'sleep', target, start - m.DAY, settings)
        if latest or not rule.get('notified'):
            add('review', str(target), review, latest and version(latest), latest=latest and latest['day'], waiting=not latest)
    if items:
        rule['due_items'] = sorted(items, key=lambda item: m.instant(item['due']))
    if before != rule:
        m.save(db, 'care', rule)
    return rule, rule.get('due_items', []), recent, rows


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


def wake_hint(root, now, chat=None):
    if not m.paired(root):
        return ''
    with m.database(root, write=True) as db:
        rule, items, current, rows = evaluate(db, now, chat)
        if not items and not current:
            return ''
        seen = m.get(db, 'sleep_seen') or {}
        changed = [day for day in current if seen.get(day) != current[day]]
        hint = f'Sleep log updated: {", ".join(changed)}.' if changed else ''
        if current and (changed or items):
            hint = (hint + ' ' + _comparison(rows, m.sleep_end(db, now.date()))).strip()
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
        if not items and changed and not rule.get('paused'):
            if until := rule.get('review') or rule.get('short_due'):
                hint += f' Agreed follow-up: {until}.'
        if changed and chat is not None and chat.bg is not None:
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
    sent = [v for v in rule['due_items'] if v['id'] in event['care_ids']]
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
    if controller and controller.can_deliver_care(now) and m.paired(root):
        with m.database(root, write=True) as db:
            rule, items, *_ = evaluate(db, now, chat)
            refs = event['care_refs']
            matched = [item['id'] for item in items if item['ref'] in refs]
            if len(matched) == len(refs):
                event['care_ids'] = matched
                projected = save(chat, event)
                if not event.get('delivery_rejected'):
                    _receipt(db, rule, event)
                return projected
    event['delivery_rejected'] = 'care_no_longer_due'
    return True
