"""Local checkups. The desktop, phone and role all use the same issue and revision."""
import json
import re
import threading
from datetime import date
from uuid import uuid4

from veil.brain import brain_health

_lock = threading.Lock()
_key = re.compile(r'\d{4}-\d{2}-\d{2}-\d{3,6}')


def archive(root, role, body=None):
    folder = brain_health.health_reports_dir(root, role) / 'archive'
    try:
        with _lock:
            if body is None:
                covers = {}
                for path in sorted(folder.glob('*.json'), reverse=True):
                    if not _key.fullmatch(path.stem):
                        continue
                    try:
                        entry = json.loads(path.read_text(encoding='utf-8'))
                        lines = [s.strip() for s in entry['report'].splitlines() if s.strip()]
                        title = lines.pop(0)[2:] if lines[0].startswith('# ') else '记忆体检'
                        summary = next((s for s in lines if not s.startswith(('#', '|', '!['))), '')
                        covers[path.stem] = {'title': title[:100], 'summary': summary[:140],
                                             'annotated': bool(entry.get('notes', '').strip())}
                    except (OSError, ValueError, KeyError, IndexError, AttributeError, TypeError):
                        covers[path.stem] = {'title': '档案读取失败', 'summary': ''}
                return 200, {'issues': list(covers), 'covers': covers}
            key = body.get('key')
            if not isinstance(key, str) or not _key.fullmatch(key):
                raise ValueError
            date.fromisoformat(key[:10])
            path = folder / (key + '.json')
            action = body.get('action')
            if action == 'create':
                if path.exists():
                    return 409, {'error': '该期已有报告，请打开原档案。'}
                report = body.get('report')
                if not isinstance(report, str) or not report.strip():
                    raise ValueError
                folder.mkdir(parents=True, exist_ok=True)
                item = {'archive_id': uuid4().hex, 'report': report, 'notes': '', 'revision': 1}
            else:
                if not path.exists():
                    return 404, {'error': '档案不存在，请刷新。'}
                try:
                    item = json.loads(path.read_text(encoding='utf-8'))
                    if not isinstance(item['report'], str) or not isinstance(item['notes'], str) or type(item['revision']) is not int:
                        raise ValueError
                except (ValueError, KeyError, TypeError):
                    return 500, {'error': '体检档案内容损坏，原文件未修改。'}
                if action == 'read':
                    if not item.get('archive_id'):
                        item['archive_id'] = uuid4().hex
                        brain_health._write_json(path, item)
                    return 200, item
                if not item.get('archive_id') or body.get('archive_id') != item['archive_id'] or body.get('revision') != item['revision']:
                    return 409, {'error': '另一端已更新，请复制未保存的文字后重新打开。'}
                if action == 'delete':
                    path.unlink()
                    return 200, {'deleted': True}
                if action in ('notes', 'append') and isinstance(body.get('text'), str):
                    text = body['text']
                    if action == 'append':
                        if not text.strip():
                            raise ValueError
                        text = text.strip()
                        headings = re.findall(r'^## +(.+)$', item['notes'], re.M)
                        if headings and headings[-1].strip() != '角色总评' and not text.startswith('## '):
                            text = '## 角色总评\n' + text
                        text = '\n\n'.join(filter(None, (item['notes'], text)))
                    item['notes'] = text
                elif action == 'resolve':
                    index = body.get('index')
                    parts = re.split(r'\n(?=## +)', item['report'])
                    count = len(parts) - int(parts[0].startswith('# '))
                    if type(index) is not int or not 0 <= index < count:
                        raise ValueError
                    item['resolved'] = sorted(set(item.get('resolved', [])) ^ {index})
                elif action != 'artwork':
                    raise ValueError
                item['revision'] += 1
            if action == 'artwork' or (action == 'create' and body.get('artwork')):
                images = body.get('artwork')
                if not isinstance(images, list) or not all(isinstance(src, str) and re.fullmatch(
                        r'data:image/(?:svg\+xml|png|jpeg|webp|gif);base64,[A-Za-z0-9+/]+=*', src) for src in images):
                    raise ValueError
                item['artwork'] = images
            brain_health._write_json(path, item)
            return 200, item
    except ValueError:
        return 400, {'error': '请检查日期、期号、报告内容和图片格式。'}
    except OSError:
        return 500, {'error': '体检档案读写失败，请检查磁盘权限。'}


def role_checkup(chat, args):
    name = 'memory_checkup'
    action = args.get('action')
    if action not in ('list', 'read', 'append'):
        return 'Use list, read or append.', '被拒绝', name
    status, result = archive(chat.store.root, chat.cfg.id, None if action == 'list' else args)
    if status != 200:
        return result['error'], '被拒绝', name
    if action == 'list':
        result = [{'key': key, 'title': cover['title']} for key, cover in result['covers'].items()]
    elif action == 'append':
        result = {'saved': True, 'revision': result['revision']}
    else:
        result = {k: result[k] for k in ('archive_id', 'revision', 'report', 'notes', 'resolved') if k in result}
    return json.dumps(result, ensure_ascii=False), '成功', name
