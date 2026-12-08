"""Small read-only weekly report: large production source files and recent growth."""

import argparse
from datetime import datetime, timedelta, timezone
import subprocess
from pathlib import PurePosixPath

SOURCE_SUFFIXES = {'.py', '.js', '.cjs', '.css', '.html'}
LARGE = 800
LIMIT = 15


def git(*args, allow_no_matches=False):
    proc = subprocess.run(['git', *args], capture_output=True, timeout=60)
    if proc.returncode and not (allow_no_matches and proc.returncode == 1):
        raise RuntimeError(f'git {args[0]} failed (exit {proc.returncode})')
    return proc.stdout.decode('utf-8')


def sizes(revision):
    result = {}
    data = git('grep', '-c', '-I', '-z', '-e', '^', revision, '--', 'veil', 'desktop',
               allow_no_matches=True)
    for record in data.splitlines():
        fname, lines = record.split('\0', 1)
        _, _, path = fname.partition(':')
        if not path.startswith('desktop/tests/') and PurePosixPath(path).suffix in SOURCE_SUFFIXES:
            result[path] = int(lines)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base', help='compare against this commit instead of seven days ago')
    args = parser.parse_args()
    since = datetime.now(timezone.utc) - timedelta(days=7)
    head = git('rev-parse', 'HEAD').strip()
    base_ref = args.base or git('rev-list', '--first-parent', '-1', f'--before={since.isoformat()}', head).strip()
    base = git('rev-parse', '--verify', '--end-of-options', f'{base_ref}^{{commit}}').strip() if base_ref else ''
    current = sizes(head)
    previous = sizes(base) if base else {}
    top = sorted((p for p, n in current.items() if n >= LARGE), key=lambda p: (-current[p], p))
    changed = sorted(
        (p for p in current.keys() | previous.keys() if max(current.get(p, 0), previous.get(p, 0)) >= LARGE
         and current.get(p, 0) != previous.get(p, 0)),
        key=lambda p: (-abs(current.get(p, 0) - previous.get(p, 0)), p),
    )

    def safe(path):
        return path.replace(chr(96), '´').replace('|', '&#124;')

    print('# VEIL 每周大文件')
    print(f'\n当前：{head[:12]}；对比：{base[:12] if base else "无可用历史"}。'
          f'只统计仓库内 veil/ 和 desktop/ 的源码，不含桌面测试。按文件总行数计，包括空行。')
    print(f'\n## 目前达到 {LARGE} 行的文件（{len(top)} 个，最多列 {LIMIT} 个）')
    for p in top[:LIMIT]:
        print(f'- `{safe(p)}`：{current[p]} 行')
    if not top:
        print('无。')
    print('\n## 大文件变化（含新跨过门槛或降到门槛以下的文件）')
    if not base:
        print('没有七天前的版本，暂不算变化。')
    elif not changed:
        print('没有变化。')
    else:
        for p in changed[:LIMIT]:
            before, after = previous.get(p, 0), current.get(p, 0)
            print(f'- `{safe(p)}`：{before} → {after} 行（{after - before:+d}）')
    print('\n行数只用来找值得看的文件，不做合并门槛。')


if __name__ == '__main__':
    main()
