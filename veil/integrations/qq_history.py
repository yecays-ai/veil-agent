"""Role-local QQ event archive using the existing durable Store; not a second chat or Brain."""

import json
from hashlib import sha256


def event_key(account, peer, kind, remote):
    token = json.dumps([account, peer, kind, str(remote)], separators=(',', ':')).encode()
    return 'qq-' + sha256(token).hexdigest()[:32]


class QQHistory:
    def __init__(self, store, role, account):
        self.store, self.path, self.account = store, f'{role}/qq-social.jsonl', account
        self.rows, self.generation, self.offset = {}, None, 0

    def _index(self):
        state, extra = self.store.incremental_state(self.path)
        if not state:
            self.rows, self.generation, self.offset = {}, None, 0
            return {}
        if state['gen'] != self.generation:
            self.rows, self.offset, self.generation = {}, 0, state['gen']
        for row in state['rows'][self.offset :]:
            if row.get('account') == self.account:
                self.rows[row['key']] = {**self.rows.get(row['key'], {}), **row}
        self.offset = len(state['rows'])
        if extra:
            result = self.rows.copy()
            for row in extra:
                if row.get('account') == self.account:
                    result[row['key']] = {**result.get(row['key'], {}), **row}
            return result
        return self.rows

    def add(self, key, peer, kind, remote, timestamp, nickname, parts, state, *, main=None):
        with self.store.mutex:
            old = self._index().get(key)
            if old and (kind != 'post' or (old['parts'] == parts and old['stamp'] == timestamp)):
                return False
            self.store.append(
                self.path,
                {
                    'key': key,
                    'account': self.account,
                    'peer': str(peer),
                    'kind': kind,
                    'remote': str(remote) if remote is not None else '',
                    'stamp': timestamp,
                    'nickname': nickname,
                    'parts': parts,
                    'state': state,
                    **({'main': main} if main else {}),
                },
            )
            return True

    def state(self, key, value, remote=None):
        with self.store.mutex:
            self.store.append(
                self.path,
                {
                    'account': self.account,
                    'key': key,
                    'state': value,
                    **({'remote': remote} if remote is not None else {}),
                },
            )

    def pending(self):
        with self.store.mutex:
            return [r for r in self._index().values() if r['state'] in ('pending', 'submitting')][:20]

    def browse(self, *, peer=None, unread=False, before=None, limit=30, owner):
        with self.store.mutex:
            rows = [
                r
                for r in reversed(self._index().values())
                if r['kind'] in ('message', 'sent', 'friend_request')
                and (r['peer'] != owner or r['kind'] == 'friend_request')
                and (not peer or r['peer'] == peer)
                and (not unread or r['state'] == 'unread')
                and (before is None or r['stamp'] <= int(before))
            ]
            rows = rows[: min(100, max(1, limit))]
            if unread:
                for row in rows:
                    self.state(row['key'], 'seen')
            return rows

    def by_key(self, key):
        with self.store.mutex:
            return self._index().get(key)

    def reply_route(self, message_id):
        """Find the original private route, including after an account change."""
        for row in self.store.read_incremental(self.path):
            if row.get('key') == message_id and row.get('kind') == 'message':
                return row['account'], row['peer']
        return None

    def reply_uncertain(self, request_id, binding):
        """Find an ordinary reply whose local or remote receipt remains unresolved."""
        if not request_id or not binding:
            return False
        account, peer = binding
        rows = {}
        for row in self.store.read_incremental(self.path):
            if row.get('account') == account:
                rows.setdefault(row['key'], {}).update(row)
        return any(row.get('peer') == peer and (row.get('main') or {}).get('request_id') == request_id
                   and row.get('state') in ('unknown', 'pending') for row in rows.values())
