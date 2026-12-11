"""Read GitHub Actions history and recent PR activity for the maintenance site."""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
import json
import os
import subprocess
from statistics import median
import sys
from pathlib import Path


def _error(raw):
    lines = raw.stderr.decode('utf-8', 'replace').strip().splitlines()
    return lines[-1] if lines else 'gh api failed'


def api(repo, suffix):
    raw = subprocess.run(
        ['gh', 'api', f'repos/{repo}/actions/{suffix}'],
        capture_output=True, timeout=30,
    )
    if raw.returncode:
        raise RuntimeError(_error(raw))
    return json.loads(raw.stdout)


def pulls(repo, state, limit):
    raw = subprocess.run(
        ['gh', 'api', f'repos/{repo}/pulls?state={state}&per_page={limit}&sort=updated&direction=desc'],
        capture_output=True, timeout=30,
    )
    if raw.returncode:
        raise RuntimeError(_error(raw))
    return json.loads(raw.stdout)


def seconds(start, end):
    return (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds()


def measure(jobs):
    final = next((j for j in jobs if j['name'] == 'offline-chat (windows-latest, 3.12)'
                  and j['conclusion'] == 'success'), None)
    if not final:
        return None
    steps = {s['name'] for s in final['steps'] if s['conclusion'] == 'success'}
    if 'Run complete regression' in steps:
        duration = seconds(final['started_at'], final['completed_at'])
        return '串行', duration, duration
    shards = [j for j in jobs if j['name'].startswith('windows-pr-shards (')
              and j['conclusion'] == 'success']
    if 'Prove Windows coverage and report the skip count' not in steps or len(shards) != 3:
        return None  # Docs-only or incomplete.
    elapsed = seconds(min(j['started_at'] for j in shards), final['completed_at'])
    used = sum(seconds(j['started_at'], j['completed_at']) for j in shards)
    return '并行', elapsed, used


def week_key(value):
    moment = datetime.fromisoformat(value)
    year, week, _ = moment.isocalendar()
    return f'{year}-W{week:02d}'


def ci_history(repo, weeks, now):
    since = (now - timedelta(weeks=weeks)).date().isoformat()
    runs = []
    truncated = False
    for page in range(1, 11):
        data = api(repo, f'workflows/tests.yml/runs?event=pull_request&status=success'
                         f'&per_page=100&page={page}&created=%3E%3D{since}')
        batch = data['workflow_runs']
        runs.extend(batch)
        if len(batch) < 100:
            break
        oldest = min(datetime.fromisoformat(run['created_at']) for run in batch)
        if oldest < now - timedelta(weeks=weeks) or len(runs) >= data['total_count']:
            break
    else:
        truncated = True
    eligible = []
    by_week = {}
    for run in runs:
        age = now - datetime.fromisoformat(run['created_at'])
        if age > timedelta(weeks=weeks) or run['run_attempt'] != 1:
            continue
        by_week.setdefault(week_key(run['created_at']), []).append(run)
    for week in sorted(by_week):
        # A busy week can contain dozens of PR runs. Four spread across the week
        # keeps the report representative without spending a minute per update.
        candidates = by_week[week]
        if len(candidates) <= 4:
            eligible.extend(candidates)
        else:
            eligible.extend(candidates[i * (len(candidates) - 1) // 3] for i in range(4))

    def sample_run(run):
        try:
            jobs = api(repo, f'runs/{int(run["id"])}/jobs?per_page=30')['jobs']
        except (RuntimeError, subprocess.SubprocessError, OSError, ValueError):
            return 'error'
        return measure(jobs)

    samples_by_run = {}
    missed = 0
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = {pool.submit(sample_run, run): run for run in eligible}
        for future in as_completed(futures):
            run = futures[future]
            try:
                samples_by_run[int(run['id'])] = future.result()
            except (RuntimeError, subprocess.SubprocessError, OSError, ValueError):
                samples_by_run[int(run['id'])] = None
    buckets = {}
    samples = 0
    for run in eligible:
        sample = samples_by_run.get(int(run['id']))
        if sample == 'error':
            missed += 1
            continue
        if not sample:
            continue
        mode, wait, usage = sample
        bucket = buckets.setdefault(week_key(run['created_at']), {})
        bucket.setdefault(mode, []).append((wait, usage))
        samples += 1
    result = []
    for week in sorted(buckets):
        modes = {}
        for mode, values in buckets[week].items():
            waits, usage = zip(*values)
            modes[mode] = {
                'samples': len(values),
                'wait_median_seconds': round(median(waits), 1),
                'usage_median_seconds': round(median(usage), 1),
            }
        result.append({'week': week, 'modes': modes})
    return result, samples, missed, len(eligible), truncated


def current_activity(repo):
    result = {'latest_tests': None, 'open_prs': [], 'recent_merged': [], 'errors': []}
    try:
        data = subprocess.run(
            ['gh', 'api', f'repos/{repo}/actions/workflows/tests.yml/runs?branch=main&per_page=3'],
            capture_output=True, timeout=30,
        )
        if data.returncode:
            raise RuntimeError('product Tests runs unavailable')
        runs = json.loads(data.stdout)['workflow_runs']
        if runs:
            run = runs[0]
            result['latest_tests'] = {
                'name': run.get('name'),
                'event': run.get('event'),
                'status': run.get('status'),
                'conclusion': run.get('conclusion'),
                'created_at': run.get('created_at'),
                'url': run.get('html_url'),
                'duration_seconds': (round(seconds(run['created_at'], run['updated_at']), 1)
                                     if run.get('updated_at') else None),
            }
    except (RuntimeError, subprocess.SubprocessError, OSError, ValueError, KeyError) as exc:
        result['errors'].append(f'产品测试状态：{exc}')
    try:
        for pr in pulls(repo, 'open', 10):
            result['open_prs'].append({
                'number': pr['number'], 'title': pr['title'], 'draft': pr.get('draft', False),
                'created_at': pr.get('created_at'), 'url': pr['html_url'],
                'branch': (pr.get('head') or {}).get('ref'),
            })
    except (RuntimeError, subprocess.SubprocessError, OSError, ValueError, KeyError) as exc:
        result['errors'].append(f'待合并 PR：{exc}')
    try:
        merged = subprocess.run(
            ['gh', 'pr', 'list', '--repo', repo, '--state', 'merged', '--limit', '100',
             '--search', 'sort:updated-desc', '--json', 'number,title,mergedAt,url'],
            capture_output=True, timeout=30,
        )
        if merged.returncode:
            raise RuntimeError(_error(merged))
        rows = sorted(json.loads(merged.stdout), key=lambda pr: pr['mergedAt'], reverse=True)
        result['recent_merged'] = [
            {'number': pr['number'], 'title': pr['title'], 'merged_at': pr['mergedAt'],
             'url': pr['url']} for pr in rows[:8]
        ]
    except (RuntimeError, subprocess.SubprocessError, OSError, ValueError, KeyError) as exc:
        result['errors'].append(f'近期合入：{exc}')
    return result


def markdown(data):
    print('\n## Windows 3.12 回归耗时')
    print(f"近 {data['window_weeks']} 周，每周最多取 4 次成功的 PR 检查。只统计首次成功跑完整套 Windows 测试的记录；"
          '等待时间含汇总、不含排队；机器用时是各 Windows 任务相加，非账单。')
    if data['history_status'] != 'ok':
        print(f"\nGitHub 暂时没有返回完整的 CI 记录：{data.get('history_error') or '未知原因'}。")
    elif not data['weeks']:
        print('\n暂无符合条件的记录。')
    else:
        print('\n| 周 | 跑法 | 样本数 | 等待中位数 | 机器用时中位数 |\n|---|---|---:|---:|---:|')
        for week in data['weeks']:
            for mode, item in week['modes'].items():
                print(f"| {week['week']} | {mode} | {item['samples']} | "
                      f"{item['wait_median_seconds']/60:.1f} 分钟 | "
                      f"{item['usage_median_seconds']/60:.1f} 分钟 |")
    activity = data.get('activity', {})
    errors = activity.get('errors') or []
    if errors:
        print('\n## 近期活动\n')
        for error in errors:
            print(f'- 未能读取：{error}')
    else:
        print(f"\n## 近期活动\n")
        print(f"- 待合并 PR：{len(activity.get('open_prs', []))} 个。")
        if activity.get('latest_tests'):
            latest = activity['latest_tests']
            print(f"- 产品测试：{latest.get('name')} / {latest.get('conclusion') or latest.get('status')}"
                  f"（{latest.get('created_at')}）。")
        if activity.get('recent_merged'):
            print(f"- 最近合入：#{activity['recent_merged'][0]['number']} "
                  f"{activity['recent_merged'][0]['title']}。")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--json', metavar='PATH', help='also write structured JSON')
    parser.add_argument('--weeks', type=int, default=12, help='CI history window in weeks')
    parser.add_argument('--repo', default=os.environ.get('GITHUB_REPOSITORY', 'yecays-ai/veil-agent'))
    parser.add_argument('--no-markdown', action='store_true')
    args = parser.parse_args()
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    now = datetime.now(timezone.utc)
    data = {
        'schema': 1,
        'generated_at': now.isoformat(timespec='seconds'),
        'repository': args.repo,
        'window_weeks': args.weeks,
        'history_status': 'ok',
        'history_error': None,
        'weeks': [],
        'samples': 0,
        'missed_job_reads': 0,
        'sampled_runs': 0,
        'activity': {},
    }
    try:
        weeks, samples, missed, sampled, truncated = ci_history(args.repo, args.weeks, now)
        data.update(weeks=weeks, samples=samples, missed_job_reads=missed, sampled_runs=sampled)
        if missed or truncated:
            data['history_status'] = 'partial'
            data['history_error'] = 'GitHub 只返回最近 1,000 次工作流。' if truncated else '部分任务详情读取失败。'
    except (RuntimeError, subprocess.SubprocessError, OSError, ValueError, KeyError) as exc:
        data['history_status'] = 'unavailable'
        data['history_error'] = str(exc)
    data['activity'] = current_activity(args.repo)
    if data['activity'].get('errors') and data['history_status'] == 'ok':
        data['history_status'] = 'partial'
    if args.json:
        path = Path(args.json)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    if not args.no_markdown:
        markdown(data)


if __name__ == '__main__':
    main()
