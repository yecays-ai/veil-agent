"""One private note can leave a passing idea that outlives the feeling."""
import json
import random
import threading
import uuid
from datetime import datetime, timedelta

from veil.core.agent_types import UserError
from veil.paths import atomic_write_bytes

MAX_TEXT_CHARACTERS = 160
MAX_ACTIVE = 40
MAX_CLOSED = 30
KEEP_AFTER_TOUCHES = 3
PASSING_FADES_AFTER = timedelta(days=3)
CLOSED_FORGOTTEN_AFTER = timedelta(days=30)
KEPT_RESURFACES_AFTER = timedelta(days=2)
SHOWN_AGAIN_AFTER = timedelta(hours=24)
STATES = ('passing', 'kept', 'done', 'dropped')

THOUGHT_TOOL = {'type': 'function', 'function': {
    'name': 'thought',
    'description': (
        'Create an independent idea or wish with text (keep=true for lasting ones). List, revisit or revise with touch, keep, finish or drop by ID.'),
    'parameters': {'type': 'object', 'properties': {
        'action': {'type': 'string', 'enum': ['create', 'touch', 'keep', 'done', 'drop', 'list']},
        'text': {'type': 'string', 'description': f'One line, at most {MAX_TEXT_CHARACTERS} characters.'},
        'keep': {'type': 'boolean'},
        'thought_id': {'type': 'string', 'description': 'Except create/list: ID from a shown idea or list.'},
        'memory_id': {'type': 'string', 'description': 'Source memory ID.'},
    }, 'required': ['action'], 'additionalProperties': False}}}


def _now():
    return datetime.now().astimezone()


def _parse(value):
    return datetime.fromisoformat(value)


class ThoughtIndex:
    def __init__(self, store, character_id, *, clock=_now, rng=None):
        self.path = store.root / character_id / 'thoughts.json'
        self.clock = clock
        self.rng = rng or random.Random()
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
                    and type(item.get('touches')) is int and _parse(item['created_at'])
                    and _parse(item['last_touched']) and isinstance(item.get('memory_ids'), list))
        except (KeyError, TypeError, ValueError):
            return False

    def _save(self, thoughts):
        data = (json.dumps({'thoughts': thoughts}, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
        atomic_write_bytes(self.path, data, mode=None, sync_parent=False)

    def _settle(self, thoughts, stamp, sources=None):
        """Passing thoughts left alone fade; old closed ones are forgotten. Ombre is untouched."""
        kept = []
        for item in thoughts:
            age = stamp - _parse(item['last_touched'])
            if item['state'] == 'passing' and age > PASSING_FADES_AFTER:
                continue
            if item['state'] in ('done', 'dropped') and age > CLOSED_FORGOTTEN_AFTER:
                continue
            kept.append(item)
        active = [item for item in kept if item['state'] in ('passing', 'kept') and self._visible(item, sources)]
        while len(active) > MAX_ACTIVE:
            weakest = min((item for item in active if item['state'] == 'passing'),
                          key=lambda item: (item['touches'], item['last_touched']), default=None)
            if weakest is None:
                break
            active.remove(weakest)
            kept.remove(weakest)
        closed = sorted((item for item in kept if item['state'] in ('done', 'dropped')),
                        key=lambda item: item['last_touched'])
        for item in closed[:max(len(closed) - MAX_CLOSED, 0)]:
            kept.remove(item)
        return kept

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
            thoughts = self._settle(self._read(), stamp, sources)
            active = [item for item in thoughts if self._visible(item, sources)]
            if action == 'list':
                self._save(thoughts)
                return self._list_text(active, stamp), '成功', 'thought list'
            text = args.get('text')
            if text is not None:
                if not isinstance(text, str) or not text.strip():
                    return 'The thought needs one short line of text.', '被拒绝', 'thought'
                text = ' '.join(text.split())
                if len(text) > MAX_TEXT_CHARACTERS:
                    return (f'Keep a thought to one line of at most {MAX_TEXT_CHARACTERS} characters; '
                            'the full story belongs in memory.'), '被拒绝', 'thought'
            memory_id = args.get('memory_id')
            if memory_id is not None and (not isinstance(memory_id, str) or not memory_id.strip()
                                          or len(memory_id) > 80):
                return 'memory_id must be a valid memory ID.', '被拒绝', 'thought'
            if action == 'create':
                if not text or type(args.get('keep', False)) is not bool or args.get('thought_id'):
                    return 'Create needs text and optionally keep=true.', '被拒绝', 'thought'
                item = next((t for t in active if t['state'] in ('passing', 'kept') and t['text'] == text), None)
                if item is None:
                    if sum(t['state'] == 'kept' for t in active) >= MAX_ACTIVE:
                        return 'No space; finish or drop an older idea first.', '被拒绝', 'thought'
                    item = dict(id=uuid.uuid4().hex[:8], text=text, state='passing', touches=1,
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
                if args.get('keep'):
                    item['state'] = 'kept'
            elif action not in ('touch', 'keep', 'done', 'drop'):
                return 'Choose touch, keep, done, drop or list.', '被拒绝', 'thought'
            else:
                target = args.get('thought_id')
                item = next((entry for entry in active if entry['id'] == target), None)
                if item is None:
                    return 'Use an existing thought ID from list.', '被拒绝', 'thought'
            if text is not None:
                item['text'] = text
            if memory_id and memory_id.strip() not in item['memory_ids']:
                item['memory_ids'] = (item['memory_ids'] + [memory_id.strip()])[-5:]
            item['last_touched'] = stamp.isoformat()
            if action == 'touch':
                item['touches'] += 1
                if item['state'] in ('done', 'dropped'):
                    item['state'] = 'passing'
                if item['state'] == 'passing' and item['touches'] >= KEEP_AFTER_TOUCHES:
                    item['state'] = 'kept'
            elif action == 'keep':
                item['state'] = 'kept'
            elif action in ('done', 'drop'):
                item['state'] = 'done' if action == 'done' else 'dropped'
            retained = self._settle(thoughts, stamp, sources)
            if item not in retained:
                return 'No space; finish or drop an older idea first.', '被拒绝', 'thought'
            self._save(retained)
            return f'Thought {item["id"]} is now {item["state"]}: {item["text"]}', '成功', f'thought {item["id"]}'

    @staticmethod
    def _list_text(thoughts, stamp):
        active = [item for item in thoughts if item['state'] in ('kept', 'passing')]
        if not active:
            return 'No thoughts are carrying on right now.'
        active.sort(key=lambda item: (item['state'] != 'kept', item['last_touched']), reverse=False)
        lines = []
        for item in active:
            days = (stamp - _parse(item['last_touched'])).days
            when = 'today' if days == 0 else f'{days} day(s) ago'
            lines.append(f'- {item["id"]} [{item["state"]}, came back {item["touches"]}x, last {when}] {item["text"]}'
                         + (f' (memory {", ".join(item["memory_ids"])})' if item['memory_ids'] else ''))
        return 'Your thoughts:\n' + '\n'.join(lines)

    def offer(self, channel, sources):
        """One shared pool. Seeing an idea in chat cannot pre-empt the next wake."""
        with self.lock:
            stamp = self.clock()
            try:
                thoughts = self._settle(self._read(), stamp, sources)
            except (UserError, OSError):
                return {}
            thoughts = [item for item in thoughts if self._visible(item, sources)]

            def fresh(item):
                try:
                    return stamp - _parse(item[channel]) > SHOWN_AGAIN_AFTER
                except (KeyError, TypeError, ValueError):
                    return True
            picks = []
            resting = [item for item in thoughts if item['state'] == 'kept' and fresh(item)
                       and stamp - _parse(item['last_touched']) > KEPT_RESURFACES_AFTER]
            if resting:
                picks.append(min(resting, key=lambda item: (item.get(channel, ''), item['last_touched'])))
            passing = [item for item in thoughts if item['state'] == 'passing' and fresh(item)]
            if passing:
                picks.append(self.rng.choice(passing))
            return {item['id']: (item['last_touched'], item['text']) for item in picks}

    def confirm_shown(self, channel, offered):
        with self.lock:
            stamp = self.clock()
            thoughts = self._read()
            changed = False
            for item in thoughts:
                if (item['state'] in ('kept', 'passing')
                        and offered.get(item['id']) == (item['last_touched'], item['text'])):
                    item[channel] = stamp.isoformat()
                    changed = True
            if changed:
                self._save(thoughts)
