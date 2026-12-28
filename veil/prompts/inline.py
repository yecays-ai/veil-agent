"""Locate model-facing prose outside the registry and reviewed runtime feedback."""
import ast
import hashlib
import re
from pathlib import Path

from veil.paths import PROJECT_ROOT as ROOT

# These contribute model text without importing prompts or constructing requests.
EXTRA_MODULES = {
    'veil/brain/memory_agent.py',
    'veil/brain/memory_native.py',
    'veil/brain/recall/recall_lifecycle.py',
    'veil/core/budget_reporting.py',
    'veil/windows/windows_desktop.py',
}

MIN_CHARS = 100
MIN_SPACES = 8
MIN_ASCII_RATIO = 0.7
MIN_CJK = 40
CJK = re.compile('[\u3400-\u9fff]')
SENTENCE = re.compile('[。！？]')
FEEDBACK = Path(__file__).with_name('inline_feedback_allowlist.txt')
REASONS = ('feedback:', 'tool-param:', 'git:', 'record:', 'ui-error:')
BASELINE = 45


def _docstrings(tree):
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = getattr(node, 'body', [])
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
                    and isinstance(body[0].value.value, str):
                found.add(id(body[0].value))
    return found


def _marked(tree):
    """Tool descriptions and per-tool description tables are managed by prompts/tools.py."""
    marked = set()

    def mark(node):
        for item in ast.walk(node):
            if isinstance(item, ast.Constant) and isinstance(item.value, str):
                marked.add(id(item))

    for node in ast.walk(tree):
        if isinstance(node, ast.keyword) and node.arg == 'description':
            mark(node.value)
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if isinstance(key, ast.Constant) and key.value == 'description':
                    mark(value)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and 'DESCRIPTION' in target.id.upper():
                    mark(node.value)
    return marked


def _is_prose(text):
    spaces = text.count(' ')
    if len(text) >= MIN_CHARS and spaces >= MIN_SPACES:
        letters = sum(1 for char in text if char.isascii() and char.isalpha())
        if letters / len(text) >= MIN_ASCII_RATIO and text.count('.') >= 2:
            return True
    return len(CJK.findall(text)) >= MIN_CJK and bool(SENTENCE.search(text))


def _rows_from_tree(tree, name):
    rows = []
    skip = _docstrings(tree) | _marked(tree)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        if id(node) in skip:
            continue
        text = node.value
        if not _is_prose(text):
            continue
        digest = hashlib.sha1(text.encode('utf-8')).hexdigest()[:12]
        rows.append({'file': name, 'line': getattr(node, 'lineno', 0), 'hash': digest,
                     'preview': re.sub(r'\s+', ' ', text)[:80], 'text': text})
    return rows


def _uses_prompts(module):
    return module in ('prompts', 'veil.prompts') or module.startswith(('prompts.', 'veil.prompts.'))


def _builds_requests(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(_uses_prompts(alias.name) for alias in node.names):
                return True
        elif isinstance(node, ast.ImportFrom):
            if _uses_prompts(node.module or '') or (node.module == 'veil' and any(a.name == 'prompts' for a in node.names)):
                return True
        elif isinstance(node, ast.Dict):
            if any(isinstance(k, ast.Constant) and k.value == 'role' for k in node.keys):
                return True
        elif isinstance(node, ast.keyword) and node.arg == 'messages':
            return True
        elif isinstance(node, ast.Assign):
            if any(isinstance(t, ast.Name) and t.id in ('messages', 'MESSAGES') for t in node.targets):
                return True
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'tool_schemas':
            return True
    return False


def prompt_sources(root):
    for path in sorted([*root.glob('*.py'), *(root / 'veil').rglob('*.py')]):
        name = path.relative_to(root).as_posix()
        if path.name == '__init__.py' or (name.startswith('veil/prompts/') and path.name != 'instructions.py'):
            continue
        try:
            tree = ast.parse(path.read_text(encoding='utf-8'), filename=name)
        except (OSError, SyntaxError, UnicodeDecodeError):
            continue
        if name in EXTRA_MODULES or _builds_requests(tree):
            yield name, tree


def collect(root=ROOT):
    return [row for name, tree in prompt_sources(root) for row in _rows_from_tree(tree, name)]


def feedback():
    try:
        lines = FEEDBACK.read_text(encoding='utf-8').splitlines()
    except OSError:
        return {}
    found = {}
    for line in lines:
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        digest, _, note = line.partition(' ')
        found[digest] = note.strip()
    return found


def update_feedback():
    lines = ['# Reviewed runtime feedback. Put prompt prose in veil/prompts/defaults.',
             '# Format: <sha1-12> <reason:...> <file>:<line> <preview>']
    seen = set()
    for row in sorted(collect(), key=lambda item: (item['file'], item['line'])):
        if row['hash'] in seen:
            continue
        seen.add(row['hash'])
        lines.append(row['hash'] + ' feedback:runtime ' + row['file'] + ':' + str(row['line']) + ' ' + row['preview'])
    FEEDBACK.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return len(seen)


if __name__ == '__main__':
    import sys
    if '--update' in sys.argv[1:]:
        print('feedback list now has', update_feedback(), 'entries')
    else:
        for row in collect():
            print(row['hash'], row['file'] + ':' + str(row['line']), row['preview'])
