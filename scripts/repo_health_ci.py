"""Read recent successful PR Windows jobs and report wait time vs runner usage."""

from datetime import datetime, timedelta, timezone
import json
import os
from statistics import median
import subprocess


def jobs_api(repo, suffix):
    raw = subprocess.check_output(
        ['gh', 'api', f'repos/{repo}/actions/{suffix}'],
        stderr=subprocess.DEVNULL, timeout=12,
    )
    return json.loads(raw)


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


def main():
    print('\n## Windows 3.12 回归耗时')
    print('近两周最多查最近 30 次成功的 PR 检查。只统计首次成功跑完整套 Windows 测试的记录；'
          '等待时间含汇总、不含排队；机器用时是各 Windows 任务相加，非账单。')
    repo = os.environ['GITHUB_REPOSITORY']
    now = datetime.now(timezone.utc)
    recent = {}
    unavailable = (subprocess.SubprocessError, OSError)
    since = (now - timedelta(days=14)).date().isoformat()
    try:
        runs = jobs_api(repo, f'workflows/tests.yml/runs?event=pull_request&status=success'
                        f'&per_page=30&created=%3E%3D{since}')['workflow_runs']
    except unavailable:
        print('\nGitHub 暂时没有返回 CI 记录。')
        return
    missed = 0
    for run in runs:
        age = now - datetime.fromisoformat(run['created_at'])
        if age > timedelta(days=14) or run['run_attempt'] != 1:
            continue  # A partial retry can mix jobs executed at different times.
        try:
            jobs = jobs_api(repo, f'runs/{int(run["id"])}/jobs?per_page=30')['jobs']
        except unavailable:
            missed += 1
            continue
        sample = measure(jobs)
        if sample:
            bucket = '近 7 天' if age <= timedelta(days=7) else '前 7 天'
            recent.setdefault((bucket, sample[0]), []).append(sample[1:])
    if missed:
        print(f'\n有 {missed} 次运行未能读到详情，不计入样本数。')
    if not recent:
        print('\n暂无符合条件的记录。')
        return
    print('\n| 区间 | 跑法 | 样本数 | 等待中位数 | 机器用时中位数 |\n|---|---|---:|---:|---:|')
    for (week, mode), samples in recent.items():
        waits, usage = zip(*samples)
        print(f'| {week} | {mode} | {len(samples)} | {median(waits)/60:.1f} 分钟 | {median(usage)/60:.1f} 分钟 |')


if __name__ == '__main__':
    main()
