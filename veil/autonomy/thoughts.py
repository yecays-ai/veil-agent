"""One private note can leave a passing idea that outlives the feeling."""
import json
import threading
import uuid
from datetime import datetime, timedelta

from veil.core.agent_types import UserError
from veil.paths import atomic_write_bytes

CLOSED_FORGOTTEN_AFTER = timedelta(days=30)
STATES = ('passing', 'kept', 'done', 'dropped')

THOUGHT_TOOL = {'type': 'function', 'function': {
    'name': 'thought',
    'description': 'Private ideas: create, list, touch/edit, keep, done or drop.',
    'parameters': {'type': 'object', 'properties': {
        'action': {'type': 'string', 'enum': ['create', 'touch', 'keep', 'done', 'drop', 'list']},
        'text': {'type': 'string'},
        'keep': {'type': 'boolean'},
        'thought_id': {'type': 'string', 'description': 'ID from an idea or list.'},
        'memory_id': {'type': 'string', 'description': 'Source memory ID.'},
    }, 'required': ['action'], 'additionalProperties': False}}}


def _now():
    return datetime.now().astimezone()


def _parse(value):
    return datetime.fromisoformat(value)


class ThoughtIndex:
    def __init__(self, store, character_id, *, clock=_now):
        self.path = store.root / character_id / 'thoughts.json'
        self.clock = clock
        self.lock = threading.Lock()

    # ---- storage --------------------------------------------------------
    def _read(self):
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return []
        except (ValueError, UnicodeError) as exc:
            raise UserError('The thought index is damaged; it was left untouched. Keep the data folder intact.') from exc
        if not isinstance(data, dict) or not isinstance(data.get('thoughts'), list):
            raise UserError('The thought index is damaged; it was left untouched. Keep the data folder intact.')
        return [item for item in data['thoughts'] if self._valid(item)]

    @staticmethod
    def _valid(item):
        try:
            return (isinstance(item, dict) and isinstance(item.get('id'), str)
                    and isinstance(item.get('text'), str) and item.get('state') in STATES
                    and _parse(item['created_at'])
                    and _parse(item['last_touched']) and isinstance(item.get('memory_ids'), list))
        except (KeyError, TypeError, ValueError):
            return False

    def _save(self, thoughts):
        data = (json.dumps({'thoughts': thoughts}, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
        atomic_write_bytes(self.path, data, mode=None, sync_parent=False)

    def _settle(self, stamp):
        return [item for item in self._read() if item['state'] in ('passing', 'kept')
                or stamp - _parse(item['last_touched']) <= CLOSED_FORGOTTEN_AFTER]

    @staticmethod
    def _visible(item, sources):
        origin = item.get('source_request')
        return (not origin or sources is None or origin in sources
                or any(key in sources for key in item.get('other_source_requests', ())))

    def invoke(self, args, *, sources=None, source=None):
        if not isinstance(args, dict):
            return 'A JSON object of arguments is required.', '被拒绝', 'thought'
        action = args.get('action')
        with self.lock:
            stamp = self.clock()
            thoughts = self._settle(stamp)
            active = [item for item in thoughts if self._visible(item, sources)]
            if action == 'list':
                return self._list_text(active), '成功', 'thought list'
            text = args.get('text')
            if text is not None:
                if not isinstance(text, str) or not text.strip():
                    return 'The idea needs text.', '被拒绝', 'thought'
                text = text.strip()
            memory_id = args.get('memory_id')
            if memory_id is not None and (not isinstance(memory_id, str) or not memory_id.strip()
                                          or len(memory_id) > 80):
                return 'memory_id must be a valid memory ID.', '被拒绝', 'thought'
            if 'keep' in args and (action not in ('create', 'touch') or type(args['keep']) is not bool):
                return 'Use keep=true with create or touch.', '被拒绝', 'thought'
            if action == 'create':
                if not text or args.get('thought_id'):
                    return 'Create needs text and optionally keep=true.', '被拒绝', 'thought'
                item = next((t for t in active if t['state'] in ('passing', 'kept') and t['text'] == text), None)
                if item is None:
                    item = dict(id=uuid.uuid4().hex[:8], text=text, state='passing',
                                created_at=stamp.isoformat(), last_touched=stamp.isoformat(), memory_ids=[])
                    if source:
                        item['source_request'] = source
                    thoughts.append(item)
                elif item.get('source_request') and not self._visible(item, {source}):
                    if source:
                        item.setdefault('other_source_requests', []).append(source)
                    else:
                        item.pop('source_request')
                        item.pop('other_source_requests', None)
            elif action not in ('touch', 'keep', 'done', 'drop'):
                return 'Choose create, touch, keep, done, drop or list.', '被拒绝', 'thought'
            else:
                target = args.get('thought_id')
                item = next((entry for entry in active if entry['id'] == target), None)
                if item is None:
                    return 'Use an existing thought ID from list.', '被拒绝', 'thought'
            if text is not None:
                item['text'] = text
            if memory_id and memory_id.strip() not in item['memory_ids']:
                item['memory_ids'].append(memory_id.strip())
            item['last_touched'] = stamp.isoformat()
            if action == 'touch' and item['state'] in ('done', 'dropped'):
                item['state'] = 'passing'
            if action == 'keep' or args.get('keep'):
                item['state'] = 'kept'
            elif action in ('done', 'drop'):
                item['state'] = 'done' if action == 'done' else 'dropped'
            self._save(thoughts)
            return f'Thought {item["id"]} is now {item["state"]}: {item["text"]}', '成功', f'thought {item["id"]}'

    @staticmethod
    def _list_text(thoughts):
        lines = [f"- {item['id']} [{item['state']}, {item['last_touched']}] {item['text']}"
                 + (f" (memory {', '.join(item['memory_ids'])})" if item['memory_ids'] else '')
                 for item in thoughts if item['state'] in ('passing', 'kept')]
        return 'Your thoughts:\n' + '\n'.join(lines) if lines else 'No thoughts are carrying on right now.'

    def offer(self, sources):
        with self.lock:
            try:
                return {item['id']: [item['last_touched'], item['state'], item['text']]
                        for item in self._read() if item['state'] in ('kept', 'passing') and self._visible(item, sources)}
            except (UserError, OSError):
                return {}
