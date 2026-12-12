"""Run the small, reviewed deep-scan set and write structured findings."""

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import time
from tempfile import TemporaryDirectory
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[1]
VULTURE_RE = re.compile(
    r'^(?P<path>.+?):(?P<line>\d+): (?P<message>.+?)'
    r'(?: \((?P<confidence>\d+)% confidence(?:, (?P<size>\d+) lines?)?\))?$'
)
SOURCE_LINK = 'https://github.com/yecays-ai/veil-agent/blob/'
CODEQL_TARGETS = {'python': 'veil', 'javascript': 'desktop'}
# Most of the pilot results came from these two broad style/cleanup rules.
CODEQL_NOISE = {'py/empty-except', 'js/automatic-semicolon-insertion'}


def run(cmd, timeout=300):
    started = time.monotonic()
    try:
        proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, timeout=timeout)
        return proc, round(time.monotonic() - started, 2)
    except subprocess.TimeoutExpired:
        return None, round(time.monotonic() - started, 2)
    except OSError:
        return None, round(time.monotonic() - started, 2)


def version(executable):
    proc, _ = run([executable, '--version'], timeout=30)
    if not proc or proc.returncode:
        return None
    text = proc.stdout.decode('utf-8', 'replace').strip()
    if not text:
        return None
    match = re.search(r'\d+\.\d+(?:\.\d+)?', text)
    return match.group(0) if match else text.splitlines()[0]


def finding_id(tool, path, key):
    raw = f'{tool}\0{path}\0{key}'.encode('utf-8')
    return hashlib.sha1(raw).hexdigest()[:16]


def vulture_findings(text):
    findings = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        match = VULTURE_RE.match(line)
        if not match:
            continue
        path = match.group('path').replace('\\', '/')
        if path.startswith('./'):
            path = path[2:]
        message = match.group('message').strip()
        key = re.sub(r'\s+', ' ', message)
        findings.append({
            'id': finding_id('vulture', path, key),
            'tool': 'vulture',
            'tool_name': 'Vulture 死代码',
            'kind': 'advice',
            'rule': 'unused-code',
            'path': path,
            'line': int(match.group('line')),
            'message': message,
            'confidence': int(match.group('confidence') or 0),
            'source_url': f'{SOURCE_LINK}main/{path}#L{match.group("line")}',
        })
    return findings


def radon_findings(text, limit=30):
    data = json.loads(text or '{}')
    rows = []
    for path, blocks in data.items():
        if not isinstance(blocks, list):
            continue
        for block in blocks:
            if block.get('rank') not in {'D', 'E', 'F'}:
                continue
            path = path.replace('\\', '/')
            name = block.get('name') or '?'
            rows.append({
                'id': finding_id('radon', path, f'{name}:{block.get("lineno")}'),
                'tool': 'radon',
                'tool_name': 'Radon 复杂度',
                'kind': 'advice',
                'rule': f'complexity-{block.get("rank")}',
                'path': path,
                'line': int(block.get('lineno') or 0),
                'message': f'{name} 复杂度 {block.get("complexity")}（等级 {block.get("rank")}）',
                'symbol': name,
                'complexity': int(block.get('complexity') or 0),
                'rank': block.get('rank'),
                'length': (int(block.get('endline') or 0) - int(block.get('lineno') or 0) + 1),
                'source_url': f'{SOURCE_LINK}main/{path}#L{block.get("lineno") or 1}',
            })
    rows.sort(key=lambda row: (-row['complexity'], row['path'], row['line']))
    total = len(rows)
    return rows[:limit], total


def tool_error(tool_id, name, exe, started, stdout, stderr):
    raw = stderr or stdout or b''
    tail = raw.decode('utf-8', 'replace').strip().splitlines()[-3:]
    return {
        'id': tool_id,
        'name': name,
        'status': 'error' if exe else 'unavailable',
        'version': None,
        'duration_seconds': started,
        'findings': [],
        'raw_count': 0,
        'note': ('未安装 ' + str(exe) + '；页面不会把未执行显示成 0 问题。' if not exe
                 else '扫描失败：' + ' / '.join(tail)),
    }


def run_vulture(exe):
    name = 'Vulture 死代码'
    if not exe:
        return tool_error('vulture', name, exe, 0, b'', b'')
    ver = version(exe)
    proc, duration = run([exe, 'veil', 'scripts', '--min-confidence', '80', '--sort-by-size'])
    if not proc or proc.returncode not in {0, 3}:
        return tool_error('vulture', name, exe, duration, proc.stdout if proc else b'',
                          proc.stderr if proc else b'')
    findings = vulture_findings(proc.stdout.decode('utf-8', 'replace'))
    return {
        'id': 'vulture',
        'name': name,
        'status': 'ok',
        'version': ver,
        'duration_seconds': duration,
        'findings': findings,
        'raw_count': len(findings),
        'note': '只扫 veil/ 与 scripts/，不扫测试。框架回调签名等固定形参可能被误报为未使用。',
    }


def run_radon(exe):
    name = 'Radon 复杂度'
    if not exe:
        return tool_error('radon', name, exe, 0, b'', b'')
    ver = version(exe)
    proc, duration = run([exe, 'cc', '-j', '-s', '-a', 'veil', 'scripts'])
    if not proc or proc.returncode:
        return tool_error('radon', name, exe, duration, proc.stdout if proc else b'',
                          proc.stderr if proc else b'')
    findings, total = radon_findings(proc.stdout.decode('utf-8', 'replace'))
    return {
        'id': 'radon',
        'name': name,
        'status': 'ok',
        'version': ver,
        'duration_seconds': duration,
        'findings': findings,
        'raw_count': total,
        'note': f'等级 D–F 共 {total} 个，页面列出最高 {len(findings)} 个。复杂度只用于找值得读的函数，不是合并门槛。',
    }


def codeql_findings(sarif, source_dir):
    findings = []
    skipped = 0
    for batch in sarif['runs']:
        # Do not publish data-flow traces, snippets or raw tool messages.
        rules = {rule['id']: rule['shortDescription']['text']
                 for rule in batch['tool']['driver'].get('rules', [])
                 if rule.get('shortDescription', {}).get('text')}
        for result in batch['results']:
            rule = result['ruleId']
            if rule in CODEQL_NOISE:
                skipped += 1
                continue
            loc = result['locations'][0]['physicalLocation']
            path = PurePosixPath(unquote(loc['artifactLocation']['uri']))
            if path.is_absolute() or '..' in path.parts:
                raise ValueError('unexpected CodeQL source path')
            path = (PurePosixPath(source_dir) / path).as_posix()
            line = loc['region']['startLine']
            finding = {
                'id': finding_id('codeql', path, f'{rule}:{line}'),
                'tool': 'codeql', 'tool_name': 'CodeQL', 'kind': 'potential',
                'rule': rule, 'path': path, 'line': line,
                'message': rules.get(rule, rule),
            }
            if result.get('codeFlows'):
                flow = json.dumps(result['codeFlows'], sort_keys=True, separators=(',', ':'))
                finding['flow_key'] = hashlib.sha256(flow.encode('utf-8')).hexdigest()
            findings.append(finding)
    return findings, skipped


def codeql_review_key(path, rule, lines, line):
    if not 1 <= line <= len(lines):
        return None
    anchor = '\n'.join(lines[max(0, line - 3):line + 2])
    return finding_id('codeql-review', path, f'{rule}\0{anchor}')


def apply_codeql_review(findings, decisions, root):
    sources = {}
    for item in findings:
        path = item['path']
        if path not in sources:
            try:
                sources[path] = (root / path).read_text(encoding='utf-8-sig').splitlines()
            except (OSError, UnicodeError):
                sources[path] = []
        key = codeql_review_key(path, item['rule'], sources[path], item['line'])
        if key and item.get('flow_key'):
            key = finding_id('codeql-flow-review', path, f'{key}:{item["flow_key"]}')
        item['review_key'] = key
    counts = Counter(item['review_key'] for item in findings)
    for item in findings:
        key = item['review_key']
        item['review'] = decisions.get(key, 'pending') if key and counts[key] == 1 else 'pending'


def run_codeql(exe):
    if exe is None:
        return tool_error('codeql', 'CodeQL', None, 0, b'', b'')
    findings, skipped = [], 0
    started = time.monotonic()
    with TemporaryDirectory(prefix='veil-codeql-') as work:
        for language, folder in CODEQL_TARGETS.items():
            database = str(Path(work) / language)
            sarif = Path(work) / f'{language}.sarif'
            suite = f'codeql/{language}-queries:codeql-suites/{language}-security-and-quality.qls'
            for command, limit in (
                (['create', database, f'--source-root={ROOT / folder}', f'--language={language}',
                  '--build-mode=none', '--threads=2'], 100),
                (['analyze', database, suite, '--format=sarif-latest', f'--output={sarif}',
                  '--threads=2', '--ram=3000'], 210),
            ):
                proc, _ = run([exe, 'database', *command], timeout=limit)
                if proc is None or proc.returncode:
                    tool = tool_error('codeql', 'CodeQL', exe, time.monotonic() - started, b'', b'')
                    tool['note'] = f'{language} {command[0]} 未完成，不发布部分结果。'
                    print(f"CodeQL {tool['note']}", file=sys.stderr)
                    return tool
            try:
                rows, ignored = codeql_findings(json.loads(sarif.read_text(encoding='utf-8')), folder)
            except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
                tool = tool_error('codeql', 'CodeQL', exe, time.monotonic() - started, b'', b'')
                tool['note'] = f'{language} 报告无法读取（{type(exc).__name__}），不发布部分结果。'
                return tool
            findings.extend(rows)
            skipped += ignored
    decisions = json.loads((ROOT / 'maintenance/codeql-review.json').read_text(encoding='utf-8'))
    apply_codeql_review(findings, decisions, ROOT)
    return {
        'id': 'codeql', 'name': 'CodeQL', 'status': 'ok', 'version': version(exe),
        'findings': findings, 'raw_count': len(findings) + skipped,
        'duration_seconds': round(time.monotonic() - started, 2),
        'note': f'Python 和桌面 JavaScript：{len(findings)} 条扫描命中，另有 {skipped} 条未展示（空异常块、自动分号）。',
    }


def load_previous(path):
    if not path:
        return None
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return None
    if not isinstance(data, dict) or data.get('schema') != 1:
        raise ValueError(f'Invalid previous maintenance scan: {path}')
    return data


def previous_success(previous):
    """Return the newest Vulture result that actually completed."""
    if not previous:
        return {}
    saved = previous.get('last_success')
    if isinstance(saved, dict) and saved:
        return dict(saved)
    for tool in previous.get('tools', []):
        if tool.get('id') == 'vulture' and tool.get('status') == 'ok':
            return {'vulture': {'findings': tool.get('findings', []),
                                'generated_at': previous.get('generated_at'),
                                'revision': previous.get('revision')}}
    return {}


def diff_findings(current, previous, tools, last_success=None):
    change_tools = {tool['id'] for tool in tools
                    if tool['id'] == 'vulture' and tool['status'] == 'ok'}
    current = [item for item in current if item['tool'] in change_tools]
    if last_success is None:
        last_success = previous_success(previous)
    baseline = last_success.get('vulture')
    if baseline is None:
        return {
            'status': 'baseline',
            'new': [],
            'persisting': [item['id'] for item in current],
            'resolved': [],
            'not_compared': sorted({item['id'] for item in tools if item['id'] not in change_tools}),
            'message': '首次采集，只建立 Vulture 基线；Radon 只展示排行和数量，不判断修复状态。',
        }
    previous_by_id = defaultdict(list)
    for item in baseline.get('findings', []):
        if item['tool'] in change_tools:
            previous_by_id[item['id']].append(item)
    pending, persisting, new = [], [], []
    for item in current:
        candidates = previous_by_id[item['id']]
        same_line = next((old for old in candidates if old['line'] == item['line']), None)
        if same_line is None:
            pending.append(item)
        else:
            candidates.remove(same_line)
            persisting.append(item['id'])
    for item in pending:
        candidates = previous_by_id[item['id']]
        if candidates:
            candidates.pop(0)
            persisting.append(item['id'])
        else:
            new.append(item)
    return {
        'status': 'compared',
        'new': new,
        'persisting': persisting,
        'resolved': [item for candidates in previous_by_id.values() for item in candidates],
        'previous_revision': baseline.get('revision'),
        'not_compared': sorted({item['id'] for item in tools if item['id'] not in change_tools}),
        'message': '只比较 Vulture 上一次成功结果；Radon 只保留排行和数量趋势，不判断修复状态。',
    }


def summary_for(tools):
    counts = {'error': None, 'potential': None, 'advice': None}
    successful = [tool for tool in tools if tool['status'] == 'ok']
    if any(tool['id'] != 'codeql' for tool in successful):
        counts['advice'] = 0
    for tool in successful:
        if tool['id'] == 'codeql':
            counts['potential'] = len(tool['findings'])
            continue
        if tool['id'] == 'radon':
            counts['advice'] += tool['raw_count']
            continue
        for finding in tool['findings']:
            kind = finding['kind']
            counts[kind] = (counts.get(kind) or 0) + 1
    failed = [tool['id'] for tool in tools if tool['status'] != 'ok']
    return {'by_kind': counts, 'failed_tools': failed, 'all_tools_ok': not failed}


def history_for(previous):
    history = []
    if previous:
        history = [item for item in previous.get('history', []) if isinstance(item, dict)]
    return history[-25:]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True, help='write structured scan JSON here')
    parser.add_argument('--previous', help='previous scan JSON for new/fixed comparison')
    parser.add_argument('--no-markdown', action='store_true')
    parser.add_argument('--codeql', action='store_true', help='include the CodeQL weekly scan')
    args = parser.parse_args()
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    revision = subprocess.run(
        ['git', 'rev-parse', 'HEAD'], cwd=ROOT, capture_output=True, text=True,
    ).stdout.strip() or 'main'
    tools = [
        run_vulture(shutil.which('vulture')),
        run_radon(shutil.which('radon')),
    ]
    if args.codeql:
        tools.append(run_codeql(shutil.which('codeql')))
    findings = [finding for tool in tools for finding in tool['findings']]
    for finding in findings:
        finding['source_url'] = (f'{SOURCE_LINK}{revision}/'
                                 f'{finding["path"]}#L{finding["line"]}')
    previous = load_previous(args.previous)
    base_success = previous_success(previous)
    changes = diff_findings(findings, previous, tools, base_success)
    summary = summary_for(tools)
    now = datetime.now(timezone.utc)
    last_success = dict(base_success)
    for tool in tools:
        if tool['id'] == 'vulture' and tool['status'] == 'ok':
            last_success['vulture'] = {
                'generated_at': now.isoformat(timespec='seconds'),
                'revision': revision,
                'findings': tool['findings'],
            }
    data = {
        'schema': 1,
        'generated_at': now.isoformat(timespec='seconds'),
        'week': now.isocalendar()[:2],
        'revision': revision,
        'tools': tools,
        'summary': summary,
        'changes': changes,
        'last_success': last_success,
        'coverage': {
            'errors': 'CodeQL 只列待核实的线索；确认 Bug 仍需复核或复现。',
            'security': 'CodeQL 每周及手动运行，不上传 GitHub Code Scanning，不新增门禁。',
        },
        'history': history_for(previous),
    }
    data['week'] = f'{data["week"][0]}-W{data["week"][1]:02d}'
    history_item = {
        'week': data['week'],
        'generated_at': data['generated_at'],
        'revision': revision,
        'counts': summary['by_kind'],
        'tool_counts': {tool['id']: tool['raw_count'] for tool in tools if tool['status'] == 'ok'},
        'failed_tools': summary['failed_tools'],
        'finding_total': len(findings),
        'pending_codeql': (sum(item.get('review') == 'pending' for item in findings
                              if item['tool'] == 'codeql')
                           if summary['by_kind']['potential'] is not None else None),
    }
    history = {item['week']: item for item in history_for(previous) if item.get('week')}
    history[data['week']] = history_item
    data['history'] = list(history.values())[-26:]
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    if not args.no_markdown:
        print('## 深度体检')
        for tool in tools:
            state = '完成' if tool['status'] == 'ok' else ('未安装' if tool['status'] == 'unavailable' else '失败')
            print(f"- {tool['name']}：{state}，{tool['duration_seconds']} 秒，"
                  f"{len(tool['findings'])} 条展示 / {tool['raw_count']} 条采集。")
        if 'vulture' in summary['failed_tools']:
            print('- Vulture 未完成：不判断新增或消失。')
        elif changes['status'] == 'baseline':
            print(f"- Vulture 首次基线：{len(changes['persisting'])} 条；Radon 只展示排行和数量。")
        else:
            print(f"- Vulture 新增 {len(changes['new'])} 条，仍存在 {len(changes['persisting'])} 条，"
                  f"已消失 {len(changes['resolved'])} 条。")
        if summary['failed_tools']:
            print(f"- 未完成工具：{', '.join(summary['failed_tools'])}；页面不会显示成 0 问题。")


if __name__ == '__main__':
    main()
