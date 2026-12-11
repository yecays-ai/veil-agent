"""Read-only repository health report: size, history, modules and large files."""

import argparse
from collections import defaultdict
from datetime import datetime, time as dt_time, timedelta, timezone
import json
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
SOURCE_SUFFIXES = {'.py', '.js', '.cjs', '.mjs', '.css', '.html', '.ps1', '.cmd', '.bat', '.vbs'}
DOC_SUFFIXES = {'.md'}
LARGE = 800
LIMIT = 15
REPO_URL = 'https://github.com/yecays-ai/veil-agent'
GENERATED_PATHS = {'desktop/emoji-data.js'}
ROOT_PRODUCTION = {
    'backup_restore.py', 'data_repair.py', 'setup_fetch.py', 'veil_agent.py', 'veil_brain.py',
    'web_agent.py', 'web_launcher.py',
}
CODE_ROOTS = {'veil', 'desktop', 'tests', 'scripts', '.github'}
ARCHIVE_PREFIXES = ('docs/tickets/', 'docs/reports/', 'docs/archive/')

CATEGORY_INFO = {
    'production': ('生产代码', 'veil/、desktop/ 与根入口中的源码；不含测试、生成文件与第三方资源。'),
    'tests': ('测试代码', 'tests/ 与 desktop/tests/ 中的测试源码。'),
    'docs': ('现行文档', 'docs/ 与根目录的 Markdown，不含历史工单与报告。'),
    'archive': ('历史文档', 'docs/tickets/、docs/reports/ 与归档 Markdown；只计文档，不计生产代码。'),
    'automation': ('维护代码', '维护面板、scripts/、CI 工作流和启动与更新脚本；不属于 Peter 运行时。'),
}
MODULE_LABELS = {
    'veil/brain': '记忆与认知',
    'veil/chat': '聊天与上下文',
    'veil/core': '核心调度与预算',
    'veil/tools': '工具与执行器',
    'veil/server': '本地服务与接入',
    'veil/windows': 'Windows 桌面操作',
    'veil/integrations': '外部集成',
    'veil/life': '生活、日程与 Lab',
    'veil/autonomy': '自主活动',
    'veil/system': '系统维护',
    'veil/persona': '角色配置',
    'veil/prompts': '提示词存储',
    'veil/root': 'veil 根文件',
    'desktop/chat': '桌面聊天界面',
    'desktop/workspace': '桌面工作台',
    'desktop/mobile': '手机页面',
    'desktop/pet': '桌宠与浮窗',
    'desktop/styles': '桌面样式',
    'desktop/shell': '桌面壳与进程',
    'desktop/other': '桌面其他',
    'root-entry': '根入口',
}


def git(*args, allow_no_matches=False):
    proc = subprocess.run(['git', *args], cwd=ROOT, capture_output=True, timeout=180)
    allowed = {0, 1} if allow_no_matches else {0}
    if proc.returncode not in allowed:
        detail = proc.stderr.decode('utf-8', 'replace').strip().splitlines()
        suffix = f': {detail[-1]}' if detail else ''
        raise RuntimeError(f'git {args[0]} failed (exit {proc.returncode}){suffix}')
    return proc.stdout


def rev_parse(ref):
    return git('rev-parse', '--verify', '--end-of-options', f'{ref}^{{commit}}').decode().strip()


def repository_url():
    try:
        raw = git('remote', 'get-url', 'origin').decode().strip()
    except RuntimeError:
        return REPO_URL
    if raw.startswith('git@github.com:'):
        return 'https://github.com/' + raw.removeprefix('git@github.com:').removesuffix('.git')
    return raw.removesuffix('.git')


def category_of(path):
    """Return (category, generated) for one tracked path."""
    if path in GENERATED_PATHS or path.startswith('.agents/'):
        return 'excluded', True
    suffix = Path(path).suffix.lower()
    if path.startswith('tests/') or path.startswith('desktop/tests/'):
        return ('tests', False) if suffix in SOURCE_SUFFIXES else ('other', False)
    if path.startswith('veil/') or path.startswith('desktop/'):
        if suffix in SOURCE_SUFFIXES:
            return 'production', False
        if suffix in DOC_SUFFIXES:
            return ('archive' if path.startswith(ARCHIVE_PREFIXES) else 'docs'), False
        return 'other', False
    if '/' not in path and suffix == '.py' and not path.startswith('test_'):
        # Before the November repository move, the runtime lived as flat root
        # modules. Counting them keeps the historical production curve honest.
        return 'production', False
    if path.startswith('prompts/') and suffix == '.py':
        return 'production', False
    if path in ROOT_PRODUCTION and suffix in SOURCE_SUFFIXES:
        return 'production', False
    if path.startswith(('scripts/', '.github/workflows/', 'maintenance/')):
        return ('automation', False) if suffix in SOURCE_SUFFIXES or suffix in {'.yml', '.yaml'} else ('other', False)
    if path.startswith('docker/') or re.fullmatch(r'[^/]+\.(ps1|cmd|bat|vbs|sh)', path):
        return 'automation', False
    if suffix in DOC_SUFFIXES:
        return ('archive', False) if path.startswith(ARCHIVE_PREFIXES) else ('docs', False)
    return 'other', False


def module_of(path):
    if path.startswith('veil/'):
        parts = path.split('/')
        if len(parts) == 2:
            return 'veil/root'
        return f'veil/{parts[1]}'
    if path.startswith('desktop/'):
        name = path.split('/')[-1]
        if name.startswith('workspace-'):
            return 'desktop/workspace'
        if name.startswith('mobile-'):
            return 'desktop/mobile'
        if name.startswith(('chat', 'fold-settings', 'desktop-visual')):
            return 'desktop/chat'
        if name.startswith(('pet', 'screen-pop')):
            return 'desktop/pet'
        if path.endswith('.css'):
            return 'desktop/styles'
        if path.endswith('.cjs'):
            return 'desktop/shell'
        return 'desktop/other'
    return 'root-entry'


def tracked_files(revision):
    raw = git('ls-tree', '-r', '--name-only', '-z', '--full-tree', revision)
    return [item.decode('utf-8') for item in raw.split(b'\0') if item]


def line_counts(revision):
    raw = git('grep', '-c', '-I', '-z', '-e', '^', revision, allow_no_matches=True)
    counts = {}
    for record in raw.splitlines():
        if b'\0' not in record:
            continue
        name, number = record.split(b'\0', 1)
        _, _, path = name.decode('utf-8', 'replace').partition(':')
        try:
            counts[path] = int(number)
        except ValueError:
            continue
    return counts


def snapshot(revision, cache=None):
    if cache is not None and revision in cache:
        return cache[revision]
    counts = line_counts(revision)
    categories = {key: {'files': 0, 'lines': 0} for key in CATEGORY_INFO}
    modules = defaultdict(lambda: {'files': 0, 'lines': 0})
    files = {}
    excluded = 0
    for path in tracked_files(revision):
        category, generated = category_of(path)
        if generated:
            excluded += 1
            continue
        if category == 'other':
            continue
        size = counts.get(path, 0)
        categories[category]['files'] += 1
        categories[category]['lines'] += size
        files[path] = {'category': category, 'lines': size}
        if category == 'production':
            module = module_of(path)
            modules[module]['files'] += 1
            modules[module]['lines'] += size
            files[path]['module'] = module
    result = {
        'revision': revision,
        'categories': categories,
        'modules': dict(modules),
        'files': files,
        'excluded_files': excluded,
    }
    if cache is not None:
        cache[revision] = result
    return result


def shifted(snapshot_data, before):
    """Compare the same module/path set and report additions, deletions and deltas."""
    old = before or {}
    old_categories = old.get('categories', {})
    deltas = {}
    for key in CATEGORY_INFO:
        current = snapshot_data['categories'].get(key, {})
        previous = old_categories.get(key, {})
        deltas[key] = {
            'files': current.get('files', 0) - previous.get('files', 0),
            'lines': current.get('lines', 0) - previous.get('lines', 0),
        }
    current_files = snapshot_data['files']
    old_files = old.get('files', {})
    added = sum(max(0, current_files[p]['lines'] - old_files.get(p, {}).get('lines', 0))
                for p in current_files if current_files[p]['category'] in CATEGORY_INFO)
    deleted = sum(max(0, old_files[p]['lines'] - current_files.get(p, {}).get('lines', 0))
                  for p in old_files if old_files[p]['category'] in CATEGORY_INFO)
    return {'categories': deltas, 'added': added, 'deleted': deleted, 'net': added - deleted}


def numstat(base, head):
    raw = git('diff', '--no-renames', '--numstat', '-z', base, head)
    changes = {}
    for record in raw.split(b'\0'):
        if not record:
            continue
        parts = record.split(b'\t', 2)
        if len(parts) != 3:
            continue
        added, deleted, name = parts
        path = name.decode('utf-8', 'replace')
        try:
            changes[path] = (int(added), int(deleted))
        except ValueError:
            continue  # Binary files have '-' in both columns.
    return changes


def change_summary(base, head):
    changes = numstat(base, head)
    by_category = {key: {'added': 0, 'deleted': 0, 'files': 0} for key in CATEGORY_INFO}
    top = []
    for path, (added, deleted) in changes.items():
        category, _ = category_of(path)
        if category not in CATEGORY_INFO:
            continue
        item = by_category[category]
        item['added'] += added
        item['deleted'] += deleted
        item['files'] += 1
        top.append((abs(added - deleted), added - deleted, added, deleted, path, category))
    top.sort(reverse=True)
    for item in by_category.values():
        item['net'] = item['added'] - item['deleted']
    return {
        'from': base,
        'to': head,
        'by_category': by_category,
        'added': sum(v['added'] for v in by_category.values()),
        'deleted': sum(v['deleted'] for v in by_category.values()),
        'net': sum(v['net'] for v in by_category.values()),
        'top_changes': [
            {'path': path, 'category': category, 'added': added, 'deleted': deleted, 'net': net}
            for _, net, added, deleted, path, category in top[:12]
        ],
    }


def commit_info(revision):
    raw = git('show', '-s', '--format=%cI%x00%s', revision).decode('utf-8', 'replace').strip()
    date, _, subject = raw.partition('\0')
    return {'hash': revision, 'short': revision[:12], 'date': date, 'subject': subject}


def recent_commits(limit=10):
    raw = git('log', '--first-parent', f'-{limit}', '--format=%H%x00%cI%x00%s', 'HEAD')
    rows = []
    for line in raw.decode('utf-8', 'replace').splitlines():
        if line.count('\0') != 2:
            continue
        revision, date, subject = line.split('\0')
        rows.append({'hash': revision, 'short': revision[:12], 'date': date, 'subject': subject})
    return rows


def week_start(day):
    return day - timedelta(days=day.weekday())


def iso_week(day):
    year, week, _ = day.isocalendar()
    return f'{year}-W{week:02d}'


def last_before(day):
    boundary = datetime.combine(day, dt_time.min, tzinfo=timezone.utc).isoformat()
    value = git('rev-list', '--first-parent', '-1', f'--before={boundary}', 'HEAD').decode().strip()
    return value or None


def truncate_day(day):
    return datetime.combine(day, dt_time.min, tzinfo=timezone.utc)


def build_series(head, head_date, weeks, cache):
    today = datetime.now(timezone.utc).date()
    this_monday = week_start(today)
    start = this_monday - timedelta(days=7 * (weeks - 1))
    series = []
    for index in range(weeks):
        monday = start + timedelta(days=7 * index)
        sunday = monday + timedelta(days=6)
        commit = last_before(sunday + timedelta(days=1))
        if not commit:
            continue
        info = commit_info(commit)
        commit_day = datetime.fromisoformat(info['date']).astimezone(timezone.utc).date()
        if not monday <= commit_day <= sunday:
            continue  # The week had no first-parent commit; never copy the prior week.
        snap = snapshot(commit, cache)
        base = last_before(monday)
        changes = change_summary(base, commit) if base else None
        full_files = []
        for path, item in snap['files'].items():
            if item['category'] in {'production', 'tests'} and item['lines'] >= LARGE:
                full_files.append((item['lines'], path, item['category']))
        full_files.sort(reverse=True)
        series.append({
            'week': iso_week(monday),
            'start': monday.isoformat(),
            'end': min(sunday, today).isoformat(),
            'commit': info,
            'categories': snap['categories'],
            'added': changes['added'] if changes else None,
            'deleted': changes['deleted'] if changes else None,
            'net': changes['net'] if changes else None,
            'top_changes': changes['top_changes'][:5] if changes else [],
            'large_files': [
                {'path': path, 'lines': lines, 'category': category}
                for lines, path, category in full_files[:8]
            ],
        })
    return series


def module_rows(current, old7, old28):
    rows = []
    for name, item in current['modules'].items():
        before7 = old7.get('modules', {}).get(name, {}).get('lines', 0)
        existed28 = name in old28.get('modules', {})
        before28 = old28.get('modules', {}).get(name, {}).get('lines', 0)
        deltas7 = {p: cur['lines'] - old7.get('files', {}).get(p, {}).get('lines', 0)
                   for p, cur in current['files'].items()
                   if cur.get('module') == name and cur['category'] == 'production'}
        shrink = [p for p, delta in deltas7.items()
                  if delta <= -100 and item['lines'] - before7 >= 0]
        rows.append({
            'id': name,
            'label': MODULE_LABELS.get(name, name),
            'lines': item['lines'],
            'files': item['files'],
            'delta_7d': item['lines'] - before7,
            'delta_28d': item['lines'] - before28 if existed28 else None,
            'existed_28d': existed28,
            'shifted_out': shrink[:5],
        })
    return sorted(rows, key=lambda row: (-row['lines'], row['id']))


def large_file_rows(current, old7, old28, limit=40):
    rows = []
    for path, item in current['files'].items():
        if item['category'] not in {'production', 'tests'} or item['lines'] < LARGE:
            continue
        before7 = old7.get('files', {}).get(path, {}).get('lines', 0)
        existed28 = path in old28.get('files', {})
        before28 = old28.get('files', {}).get(path, {}).get('lines', 0)
        row = {
            'path': path,
            'lines': item['lines'],
            'category': item['category'],
            'delta_7d': item['lines'] - before7,
            'delta_28d': item['lines'] - before28 if existed28 else None,
            'existed_28d': existed28,
        }
        if item.get('module'):
            row['module'] = item['module']
            row['module_label'] = MODULE_LABELS.get(item['module'], item['module'])
        rows.append(row)
    rows.sort(key=lambda row: (-row['lines'], row['path']))
    return rows[:limit]


def growth_rows(current, old7, old28):
    modules, files = [], []
    for name, item in current['modules'].items():
        if name not in old28.get('modules', {}):
            continue
        d7 = item['lines'] - old7.get('modules', {}).get(name, {}).get('lines', 0)
        d28 = item['lines'] - old28['modules'][name]['lines']
        if d7 > 0 and d28 > 0:
            modules.append({'id': name, 'label': MODULE_LABELS.get(name, name),
                            'lines': item['lines'], 'delta_7d': d7, 'delta_28d': d28})
    for path, item in current['files'].items():
        if item['category'] not in {'production', 'tests'} or path not in old28.get('files', {}):
            continue
        d7 = item['lines'] - old7.get('files', {}).get(path, {}).get('lines', 0)
        d28 = item['lines'] - old28['files'][path]['lines']
        if d7 > 0 and d28 > 0:
            files.append({'path': path, 'category': item['category'], 'lines': item['lines'],
                          'delta_7d': d7, 'delta_28d': d28})
    modules.sort(key=lambda row: (-row['delta_7d'], row['id']))
    files.sort(key=lambda row: (-row['delta_7d'], row['path']))
    return modules[:8], files[:10]


def shrink_watch(current, old7):
    rows = []
    for path, item in old7.get('files', {}).items():
        if item['category'] != 'production':
            continue
        delta = current['files'].get(path, {}).get('lines', 0) - item['lines']
        module = item.get('module')
        if delta > -100 or not module:
            continue
        module_now = current['modules'].get(module, {}).get('lines', 0)
        module_before = old7.get('modules', {}).get(module, {}).get('lines', 0)
        module_delta = module_now - module_before
        if module_delta >= 0:
            rows.append({'path': path, 'delta_7d': delta, 'module': module,
                         'module_label': MODULE_LABELS.get(module, module),
                         'module_delta_7d': module_delta})
    rows.sort(key=lambda row: (row['delta_7d'], row['path']))
    return rows[:8]


def build_report(history_weeks=26, compare_base=None):
    head = rev_parse('HEAD')
    info = commit_info(head)
    head_date = datetime.fromisoformat(info['date'])
    cache = {}
    current = snapshot(head, cache)
    base7 = rev_parse(compare_base) if compare_base else last_before((head_date - timedelta(days=7)).date())
    base28 = last_before((head_date - timedelta(days=28)).date())
    old7 = snapshot(base7, cache) if base7 else None
    old28 = snapshot(base28, cache) if base28 else None
    series = build_series(head, head_date, history_weeks, cache)
    today = datetime.now(timezone.utc).date()
    head_day = head_date.astimezone(timezone.utc).date()
    this_monday = week_start(today)
    has_week_commits = head_day >= this_monday
    week_base = last_before(this_monday) if has_week_commits else None
    week_change = change_summary(week_base, head) if week_base else None
    rolling_base = last_before((head_date - timedelta(days=7)).date())
    rolling_change = change_summary(rolling_base, head) if rolling_base else None
    week_changes = week_change['by_category'].get('production', {}) if week_change else {}
    modules = module_rows(current, old7 or {}, old28 or {})
    growing_modules, growing_files = growth_rows(current, old7 or {}, old28 or {})
    large = large_file_rows(current, old7 or {}, old28 or {})
    production = current['categories']['production']
    tests = current['categories']['tests']
    docs = current['categories']['docs']
    archive = current['categories']['archive']
    automation = current['categories']['automation']
    counted_lines = sum(item['lines'] for item in current['categories'].values())
    counted_files = sum(item['files'] for item in current['categories'].values())
    categories = []
    for key, (label, note) in CATEGORY_INFO.items():
        item = current['categories'][key]
        before = (old7 or current)['categories'][key]['lines']
        categories.append({'id': key, 'label': label, 'note': note, 'files': item['files'],
                           'lines': item['lines'], 'delta_7d': item['lines'] - before})
    report = {
        'schema': 1,
        'generated_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        'repository': repository_url(),
        'revision': info,
        'methodology': {
            'line_unit': '按 Git 跟踪文本文件的物理行统计，包含空行与注释，不按字节或 token。',
            'code': '生产代码 + 测试代码 + 维护代码。',
            'excludes': 'desktop/emoji-data.js（生成文件）、.agents/、二进制资源、锁文件与配置数据不计入代码体积。',
            'archive': 'docs/tickets/ 与 docs/reports/ 单列为历史文档，绝不并入生产代码。',
            'history': '按 UTC 自然周，从第一父提交重建；没有提交的周不生成。',
            'structure': '2026-11 的仓库目录重构会让模块名前后不一致；跨重构只比较总体积，不把“新模块”误写成新增代码。',
        },
        'totals': {
            'tracked_files': len(tracked_files(head)),
            'counted_files': counted_files,
            'excluded_files': current['excluded_files'],
            'lines': counted_lines,
            'code_lines': production['lines'] + tests['lines'] + automation['lines'],
            'production_lines': production['lines'],
            'production_files': production['files'],
            'test_lines': tests['lines'],
            'test_files': tests['files'],
            'doc_lines': docs['lines'] + archive['lines'],
            'doc_files': docs['files'] + archive['files'],
            'current_doc_lines': docs['lines'],
            'archive_lines': archive['lines'],
            'automation_lines': automation['lines'],
        },
        'categories': categories,
        'week': {
            'week': iso_week(this_monday),
            'start': this_monday.isoformat(),
            'end': head_day.isoformat() if has_week_commits else today.isoformat(),
            'has_commits': has_week_commits,
            'base': week_base,
            'added': week_change['added'] if week_change else None,
            'deleted': week_change['deleted'] if week_change else None,
            'net': week_change['net'] if week_change else None,
            'production_added': week_changes.get('added'),
            'production_deleted': week_changes.get('deleted'),
            'production_net': week_changes.get('net'),
        },
        'rolling_7d': {
            'added': rolling_change['added'] if rolling_change else None,
            'deleted': rolling_change['deleted'] if rolling_change else None,
            'net': rolling_change['net'] if rolling_change else None,
            'production_net': rolling_change['by_category']['production']['net'] if rolling_change else None,
        },
        'comparison': {'base_7d': base7, 'base_28d': base28},
        'series': series,
        'recent_commits': recent_commits(),
        'modules': modules,
        'large_files': large,
        'growing_modules': growing_modules,
        'growing_files': growing_files,
        'shrink_watch': shrink_watch(current, old7 or {}),
    }
    return report


def print_markdown(report):
    totals = report['totals']
    week = report['week']
    print('# VEIL 每周仓库维护')
    print(f"\n当前：`{report['revision']['short']}`（{report['revision']['date']}）；"
          f"{report['revision']['subject']}")
    print(f"统计：{totals['production_lines']} 行生产代码 / {totals['test_lines']} 行测试 / "
          f"{totals['doc_lines']} 行文档（其中历史归档 {totals['archive_lines']}）/ "
          f"{totals['automation_lines']} 行维护脚本。")
    print(f"本周（{week['start']} 至 {week['end']}）：新增 {week['added']} 行，删除 {week['deleted']} 行，"
          f"净 {week['net']:+d} 行；生产代码净 {week['production_net']:+d} 行。" if week['net'] is not None
          else '\n本周没有足够的 Git 历史，暂不计算新增/删除。')
    print('\n## 模块变化（按生产代码总行数）')
    print('| 模块 | 行数 | 文件 | 近 7 天 | 近 28 天 |')
    print('|---|---:|---:|---:|---:|')
    for row in report['modules'][:LIMIT]:
        delta28 = f"{row['delta_28d']:+d}" if row['delta_28d'] is not None else '新模块'
        print(f"| {row['label']} | {row['lines']} | {row['files']} | {row['delta_7d']:+d} | {delta28} |")
    if report['shrink_watch']:
        print('\n文件在缩、所属模块没有缩小，先别当作瘦身成功：')
        for row in report['shrink_watch']:
            print(f"- `{row['path']}` {row['delta_7d']:+d} 行；{row['module_label']} 整体 {row['module_delta_7d']:+d} 行。")
    print(f'\n## 目前达到 {LARGE} 行的文件（最多列 {LIMIT} 个）')
    for row in report['large_files'][:LIMIT]:
        print(f"- `{row['path']}`：{row['lines']} 行（近 7 天 {row['delta_7d']:+d}）")
    if not report['large_files']:
        print('无。')
    print('\n## 持续增长')
    if not report['growing_modules']:
        print('近 7 天和近 28 天同时增长的模块：无。')
    else:
        print('模块：' + '；'.join(f"{row['label']}（{row['delta_7d']:+d}）" for row in report['growing_modules']))
    if report['growing_files']:
        print('\n文件：')
        for row in report['growing_files'][:8]:
            print(f"- `{row['path']}`：近 7 天 {row['delta_7d']:+d}，近 28 天 {row['delta_28d']:+d}。")
    print('\n行数只用来找值得看的文件和模块，不做合并门槛；文件缩小但模块未缩小，会单独提示。')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base', help='compare against this commit instead of seven days ago')
    parser.add_argument('--json', metavar='PATH', help='also write a structured JSON snapshot')
    parser.add_argument('--history-weeks', type=int, default=26, help='weekly history points (default 26)')
    parser.add_argument('--no-markdown', action='store_true', help='only write JSON')
    args = parser.parse_args()
    try:
        if hasattr(sys.stdout, 'reconfigure'):
            sys.stdout.reconfigure(encoding='utf-8')
        report = build_report(max(1, args.history_weeks), compare_base=args.base)
        if args.json:
            path = Path(args.json)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        if not args.no_markdown:
            print_markdown(report)
    except (RuntimeError, OSError, ValueError) as exc:
        print(f'仓库健康统计失败：{exc}', file=sys.stderr)
        raise SystemExit(1)


if __name__ == '__main__':
    main()
