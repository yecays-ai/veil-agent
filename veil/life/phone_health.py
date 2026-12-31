"""Normalize iPhone sleep stages before writing a snapshot or a daily measurement."""

import re
from collections import Counter
from datetime import datetime, timedelta

STAMP = r'\d{4}年\d{1,2}月\d{1,2}日\s+\d{1,2}:\d{2}'
DATE = '%Y年%m月%d日 %H:%M'
STAGES = {'Core', 'Deep', 'REM', 'Awake', 'In Bed', 'Asleep'}
ALIASES = {
    '核心睡眠': 'Core',
    '深度睡眠': 'Deep',
    '快速眼动睡眠': 'REM',
    '清醒': 'Awake',
    '在床': 'In Bed',
    '睡着': 'Asleep',
}
SAMPLE = re.compile(rf'({STAMP})\s*\|\s*(\d+(?:\.\d+)?)\s*(?:bpm|count/min|次/分)?')
SLEEP_LINE = re.compile(rf'({STAMP})\s*→\s*({STAMP})\s*(Core|Deep|REM|Awake|In Bed|Asleep|{"|".join(ALIASES)})')


def instant(value):
    if not isinstance(value, str):
        raise ValueError('需要带时区的采集时间')
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        raise ValueError('时间缺少时区')
    return dt


def number(value, *, ceiling, allow_zero=True):
    if type(value) not in (int, float) or not 0 <= value <= ceiling or (not allow_zero and not value):
        raise ValueError('指标数值无效')
    return value


def valid_source(value, *, allow_legacy=False):
    return (
        isinstance(value, str)
        and (allow_legacy or value != 'legacy')
        and re.fullmatch(r'[A-Za-z0-9_.-]{1,48}', value) is not None
    )


def sleep_totals(intervals, samples=(), *, wake_day=None):
    """In-bed spans cannot bridge a gap. Awake intervals can connect adjacent sleep stages."""
    groups = []
    right = None
    intervals = sorted(intervals)
    for start, end, stage in intervals:
        if stage not in STAGES or start >= end or end - start > timedelta(hours=26):
            raise ValueError('睡眠阶段或起止时间无效')
        if stage == 'In Bed':
            continue
        if right is None or start > right:
            groups.append([])
        groups[-1].extend(((start, stage, 1), (end, stage, -1)))
        right = max(end, right) if right else end
    options = []
    for group in groups:
        last = max((at for at, stage, change in group if stage != 'Awake' and change < 0), default=None)
        if last is None or wake_day and last.date() != wake_day:
            continue
        item = _period_totals(group, samples)
        if 'incomplete' in item:
            return item
        if not wake_day or item['end'][:10] == str(wake_day):
            options.append(item)
    if not options:
        return {} if wake_day else {'incomplete': '未记录有效睡眠阶段'}
    result = options[0] if len(options) == 1 else dict(incomplete='多段睡眠，请确认主睡眠', choices=options)
    if wake_day:
        # The Shortcut reads adjacent dates. Discard their stages before storing any detail.
        spans = [(instant(p['start']), instant(p['end'])) for p in options]
        intervals = [
            (a, b, k) for a, b, k in intervals if k != 'In Bed' and any(a < end and b > start for start, end in spans)
        ]
    result['segments'] = [[a.isoformat(), b.isoformat(), k] for a, b, k in intervals]
    return result


def _period_totals(edges, samples):
    active, seconds = Counter(), Counter()
    previous = None
    asleep, waking = [], []
    for at, stage, change in sorted(edges):
        if previous is not None and at > previous and active:
            labels = set(active) - {'Asleep'} or {'Asleep'}
            if len(labels) > 1:
                return {'incomplete': '睡眠阶段冲突'}
            label = labels.pop()
            seconds[label] += (at - previous).total_seconds()
            runs = waking if label == 'Awake' else asleep
            if runs and runs[-1][1] == previous:
                runs[-1] = (runs[-1][0], at)
            else:
                runs.append((previous, at))
        active[stage] += change
        if not active[stage]:
            del active[stage]
        previous = at
    if not asleep:
        return {'incomplete': '未记录有效睡眠阶段'}
    first, last = asleep[0][0], asleep[-1][1]
    if last - first > timedelta(hours=26):
        return {'incomplete': '需要按主睡眠和小睡分开上报'}
    info = dict(
        start=first.isoformat(),
        end=last.isoformat(),
        stages=dict(seconds),
        seconds=sum(seconds.values()) - seconds['Awake'],
        awake=seconds['Awake'],
    )
    # Only awake runs bracketed by recorded sleep count as night awakenings.
    middle = [(end - start).total_seconds() for start, end in waking if first < start and end < last]
    if middle or seconds.keys() & {'Core', 'Deep', 'REM'}:
        info.update(awakenings=len(middle), night_awake=sum(middle), longest_awake=max(middle, default=0))
    values = [v for at, v in samples if any(left <= at < right for left, right in asleep)]
    if values:
        info['sleep_hr'] = dict(min=min(values), max=max(values), count=len(values))
    return info


def text_sleep(content, samples=(), *, wake_day=None):
    matches = SLEEP_LINE.findall(content)
    if content.count('→') != len(matches):
        if wake_day:
            raise ValueError('存在无法识别的睡眠阶段')
        return {'incomplete': '存在无法识别的睡眠阶段'}
    if not matches:
        return {}
    try:
        intervals = [
            (datetime.strptime(a, DATE).astimezone(), datetime.strptime(b, DATE).astimezone(), ALIASES.get(k, k))
            for a, b, k in matches
        ]
        # Legacy phone snapshots can include fragments of yesterday's night.
        target = wake_day or max((end.date() for _, end, k in intervals if k not in ('Awake', 'In Bed')), default=None)
        return sleep_totals(intervals, samples, wake_day=target)
    except (ValueError, OverflowError, OSError) as exc:
        if wake_day:
            raise ValueError('睡眠阶段时间无效') from exc
        return {'incomplete': '睡眠阶段时间无效'}


def legacy_sleep(content, samples=()):
    info = text_sleep(content, samples)
    if 'end' not in info and 'choices' not in info:
        return None
    if not samples and 'choices' not in info:
        match = re.search(r'睡眠心率：(\d+(?:\.\d+)?)–(\d+(?:\.\d+)?) 次/分（(\d+) 个睡着时样本）', content)
        if match:
            info['sleep_hr'] = dict(min=float(match[1]), max=float(match[2]), count=int(match[3]))
    return info.get('choices', [info])[-1]['end'][:10], info


def day_header(content):
    fields = content.split('；')
    source = next((v.partition('：')[2].strip() for v in fields if v.startswith('日结来源：')), '')
    stamp = next((v.partition('：')[2].strip() for v in fields if v.startswith('采集时间：')), '')
    if not valid_source(source):
        raise ValueError('请填写已核对的日结来源')
    for pattern in (DATE, DATE + ':%S', '%Y/%m/%d %H:%M', '%Y-%m-%d %H:%M'):
        try:
            observed = datetime.strptime(stamp, pattern).astimezone()
            break
        except ValueError:
            continue
    else:
        raise ValueError('采集时间需要包含年月日和时分')
    return source, observed, '；'.join(v for v in fields if not v.startswith(('日结来源：', '采集时间：')))


def snapshot_measurements(label, content, at, sleep=None):
    observed = datetime.fromtimestamp(at).astimezone()
    if label == '睡眠':
        if parsed := sleep or legacy_sleep(content):
            day, body = parsed
            if any(instant(seg[1]).timestamp() > at + 60 for seg in body['segments']):
                raise ValueError('睡眠时间不能晚于采集时间')
            yield 'sleep', day, 'legacy', observed, 'choices' not in body, body
        return
    source = 'legacy'
    if '日结来源：' in content:
        source, observed, content = day_header(content)
        if observed.timestamp() > at + 60:
            raise ValueError('采集时间不能在未来')

    # Shortcut list variables expand as parallel lines of dates and values.
    def measurement(stamp):
        moment = datetime.strptime(stamp, DATE).astimezone()
        if moment.timestamp() > at + 60:
            raise ValueError('测量时间不能在未来')
        return moment

    dates = re.search(r'步数日期：\s*(.*?)；步数：\s*(.*?)(?:；心率时间：|$)', content)
    heart = re.search(rf'心率时间：\s*({STAMP})；心率：\s*(\d+(?:\.\d+)?)(?:\s*(?:次/分|bpm))?(?:；|$)', content)
    if dates and any(v.strip('； ') for v in dates.groups()):
        days, counts = ([x.strip() for x in field.strip('；').split('；')] for field in dates.groups())
        if len(days) != len(counts) or len(days) > 128:
            raise ValueError('步数日期和数值需要一一对应，每批最多 128 天')
        seen = set()
        for day, value in zip(days, counts):
            if not re.fullmatch(STAMP, day):
                raise ValueError('步数日期应带年月日和时间')
            measured = measurement(day)
            if measured.date() in seen:
                raise ValueError('每天只能有一个步数值，请先按天分组并核对来源')
            seen.add(measured.date())
            if not re.fullmatch(r'(?:\d+|\d{1,3}(?:,\d{3})+)\s*步?', value):
                raise ValueError('步数需要非负整数')
            count = number(int(value.replace(',', '').removesuffix('步').strip()), ceiling=10000000)
            body = dict(count=count)
            if source == 'legacy':
                body['unverified'] = True
            # Only the three full days inside a rolling four-day query are settled.
            complete = source != 'legacy' and 1 <= (observed.date() - measured.date()).days <= 3
            version = measured if source == 'legacy' and len(days) == 1 else observed
            yield 'steps', str(measured.date()), source, version, complete, body
    if heart:
        measured = measurement(heart[1])
        body = dict(latest=number(float(heart[2]), ceiling=1000, allow_zero=False), measured_at=measured.isoformat())
        yield 'heart', str(measured.date()), source, measured, False, body


def snapshot_lines(lines, event_names):
    """Normalize old Shortcuts text. A raw sample is never a fallback detail."""
    sections = []
    for line in lines:
        line = line.strip()
        if line.startswith('快照 '):
            sections.append([line])
        elif line:
            if not sections or line.partition(' ')[0] in event_names or re.match(r'\d{4}-\d\d-\d\dT.*\|', line):
                raise ValueError('请将快照和普通活动分批上报')
            sections[-1].append(line)
    for section in sections:
        title, *rest = section
        sleep = None
        if title.split()[:2] == ['快照', '睡眠']:
            marker = next((i for i, item in enumerate(rest) if item.startswith('睡眠心率样本')), None)
            if marker is not None:
                samples = []
                for item in [rest[marker].removeprefix('睡眠心率样本').strip(' ：:'), *rest[marker + 1 :]]:
                    if item:
                        match = SAMPLE.fullmatch(item)
                        if not match:
                            raise ValueError('睡眠心率样本格式错误')
                        samples.append(
                            (
                                datetime.strptime(match[1], DATE).astimezone(),
                                number(float(match[2]), ceiling=1000, allow_zero=False),
                            )
                        )
                rest = rest[:marker]
                sleep = legacy_sleep('；'.join([title, *rest]), samples)
                hr = sleep[1].get('sleep_hr') if sleep else None
                rest.append(
                    (
                        f'睡眠心率：{hr["min"]:g}–{hr["max"]:g} 次/分（{hr["count"]} 个睡着时样本）'
                        if hr
                        else '睡眠心率：暂无可匹配的样本'
                    )
                )
        result = title + ' ' + '；'.join(rest)
        if '睡眠心率样本' in result or re.search(r'\d{1,2}:\d\d\s*\|', result):
            raise ValueError('样本必须单独列在睡眠心率样本之后')
        yield result.strip(), sleep


def select_period(body, start, end=None):
    choices = body.get('choices', [])
    matches = [v for v in choices if v['start'] == start and (not end or v['end'] == end)]
    if len(matches) != 1:
        return None
    selected = matches[0]
    wake = selected['end'][:10]
    naps = sum(v['seconds'] for v in choices if not overlap(v, selected) and v['end'][:10] == wake)
    return dict(selected, nap_seconds=naps + body.get('nap_seconds', 0), confirmed=True)


def merge_sleep(previous, old_segments, current, segments, *, legacy):
    # A lone same-day stage gives no evidence that this was the main sleep.
    single = len(current.get('stages', {})) == 1 and current['start'][:10] == current['end'][:10]
    if single and not previous.get('confirmed') and previous != current:
        candidate = dict(choices=[current], incomplete='仅有单段睡眠，请确认是否为主睡眠')
    else:
        candidate = current
    before = previous.get('choices', [previous])
    after = current.get('choices', [current])
    if 'end' not in before[0]:
        return candidate, segments
    if legacy and 'choices' in previous:
        day = after[-1]['end'][:10]
        same_day = [p for p in before if p['end'][:10] == day]
        if len(same_day) != len(before):
            if not same_day:
                return candidate, segments
            before = same_day
            previous = before[0] if len(before) == 1 else dict(previous, choices=before)
            old_segments = [
                row for row in old_segments or [] if any(row[0] < p['end'] and row[1] > p['start'] for p in before)
            ]
    if 'choices' in previous and all(period in before for period in after):
        return previous, old_segments
    # A shorter interval may be a late fragment. A new awake stage inside the same interval is a correction.
    protect = previous.get('confirmed')
    if 'end' in previous and 'stages' in current and overlap(previous, current):
        clipped = instant(current['end']) < instant(previous['end']) or instant(current['start']) > instant(
            previous['start']
        )
        lost_detail = (
            previous.get('night_awake') and not current.get('night_awake') and len(current.get('stages', {})) == 1
        )
        # Only matching subintervals are redundant. A changed stage still requires a decision.
        if lost_detail or (legacy and clipped):
            return None
        if clipped and segments and old_segments and all(
            any(k == stage and instant(left) <= instant(a) and instant(b) <= instant(right)
                for left, right, k in old_segments)
            for a, b, stage in segments if stage != 'In Bed'
        ):
            return None
        protect = protect or clipped
    # Replaying a confirmed batch preserves the choice. A changed period needs a new decision.
    if protect:
        selected = select_period(current, previous['start'], previous['end']) if 'choices' in current else current
        if selected and all(selected[k] == previous[k] for k in ('start', 'end')):
            if len(after) > 1 and any(selected[k] != previous.get(k, 0) for k in ('seconds', 'nap_seconds')):
                return candidate, segments
            return dict(
                selected, confirmed=True, nap_seconds=selected.get('nap_seconds', previous.get('nap_seconds', 0))
            ), segments
        keep = [{k: v for k, v in previous.items() if k not in ('confirmed', 'nap_seconds')}]
    else:
        keep = [r for r in before if not any(overlap(r, part) for part in after)]
    if not keep:
        return candidate, segments
    periods = sorted(keep + after, key=lambda r: r['start'])
    result = dict(choices=periods, incomplete='多段睡眠，请确认主睡眠')
    # Competing revisions overlap. Never show a mixture of their stages as one night's detail.
    if protect and any(overlap(previous, r) for r in after):
        result['incomplete'] = '睡眠时段已有修订，请重新确认'
        result['nap_seconds'] = previous.get('nap_seconds', 0) if len(after) == 1 else 0
        return result, segments
    detail = (old_segments or []) + (segments or [])
    return result, sorted({tuple(r) for r in detail}) or None


def overlap(p, q):
    return instant(p['start']) < instant(q['end']) and instant(q['start']) < instant(p['end'])


def structured_sleep(value, day, observed):
    if isinstance(value, str):
        # The Shortcut reads neighbouring dates to avoid cutting a night at midnight.
        if '→' not in value or '|' in value:
            raise ValueError('请传睡眠分期文本，不含原始心率样本')
        info = text_sleep(value, wake_day=day)
        if any(instant(seg[1]) > observed for seg in info.get('segments', [])):
            raise ValueError('睡眠时间不能晚于采集时间')
        return info
    if not isinstance(value, dict) or not value.keys() <= {
        'stages',
        'samples',
        'nap_seconds',
        'start',
        'end',
        'seconds',
    }:
        raise ValueError('睡眠格式错误')
    if 'stages' in value:
        if 'seconds' in value or 'start' in value or 'end' in value:
            raise ValueError('请选择阶段或主睡眠汇总')
        stages = value['stages']
        samples = value.get('samples', [])
        if not isinstance(stages, list) or not isinstance(samples, list):
            raise ValueError('睡眠阶段与样本需要数组')
        intervals = []
        for stage in stages:
            if not isinstance(stage, dict) or not isinstance(stage.get('stage'), str):
                raise ValueError('睡眠阶段格式错误')
            start, end = instant(stage.get('start')), instant(stage.get('end'))
            if end > observed or abs((day - end.date()).days) > 1:
                raise ValueError('睡眠与上报日期不符')
            intervals.append((start, end, stage['stage']))
        readings = []
        for item in samples:
            if not isinstance(item, dict):
                raise ValueError('心率样本格式错误')
            readings.append((instant(item.get('at')), number(item.get('bpm'), ceiling=1000, allow_zero=False)))
        info = sleep_totals(intervals, readings)
        if 'incomplete' in info and 'choices' not in info:
            return info
        end = instant(info.get('choices', [info])[-1]['end'])
    else:
        if 'samples' in value:
            raise ValueError('心率样本需要睡眠阶段')
        start, end = instant(value.get('start')), instant(value.get('end'))
        seconds = number(value.get('seconds'), ceiling=(end - start).total_seconds(), allow_zero=False)
        if end > observed or end - start > timedelta(hours=26):
            raise ValueError('睡眠与采集时间不符')
        info = dict(start=start.isoformat(), end=end.isoformat(), seconds=seconds)
    if end.date() != day:
        raise ValueError('主睡眠按醒来日归档')
    if 'nap_seconds' in value:
        info['nap_seconds'] = number(value['nap_seconds'], ceiling=86400)
    return info
