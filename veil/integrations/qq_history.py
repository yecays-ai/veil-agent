"""Role-local QQ event archive using the existing durable Store; not a second chat or Brain."""

import json
from itertools import islice
from hashlib import sha256


def event_key(account, peer, kind, remote):
    token = json.dumps([account, peer, kind, str(remote)], separators=(',', ':')).encode()
    return 'qq-' + sha256(token).hexdigest()[:32]


class QQHistory:
    def __init__(self, store, role, account):
        self.store, self.path, self.account = store, f'{role}/qq-social.jsonl', account
        self.rows, self.generation, self.offset = {}, None, 0
        self.pending_keys = {}
        self.unconfirmed_keys = set()

    def _index(self):
        state, extra = self.store.incremental_state(self.path)
        if not state:
            self.rows, self.generation, self.offset = {}, None, 0
            self.pending_keys.clear()
            self.unconfirmed_keys.clear()
            return self.rows
        if state['gen'] != self.generation:
            self.rows, self.offset, self.generation = {}, 0, state['gen']
            self.pending_keys.clear()
            self.unconfirmed_keys.clear()
        for row in state['rows'][self.offset:]:
            key = row['key']
            merged = self.rows[key] = {**self.rows.get(key, {}), **row}
            if merged.get('main') and merged['state'] in ('unknown', 'pending'):
                self.unconfirmed_keys.add(key)
            else:
                self.unconfirmed_keys.discard(key)
            if merged['account'] == self.account:
                if merged['state'] in ('pending', 'submitting'):
                    self.pending_keys[key] = None
                else:
                    self.pending_keys.pop(key, None)
        self.offset = len(state['rows'])
        if extra:
            result = self.rows.copy()
            for row in extra:
                result[row['key']] = {**result.get(row['key'], {}), **row}
            return result
        return self.rows

    def add(self, key, peer, kind, remote, timestamp, nickname, parts, state, *, main=None, autonomy=None):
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
                    **({'autonomy': autonomy} if autonomy else {}),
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

    def pending(self, owner):
        with self.store.mutex:
            rows = self._index()
            candidates = (rows[key] for key in self.pending_keys) if rows is self.rows else rows.values()
            return list(islice((r for r in candidates if r['account'] == self.account
                                and r['state'] in ('pending', 'submitting')
                                and (r['kind'] == 'sent' or r['peer'] == owner)), 20))

    def browse(self, *, peer=None, unread=False, before=None, limit=30, owner):
        with self.store.mutex:
            rows = list(islice((
                r
                for r in reversed(self._index().values())
                if r['account'] == self.account and r['kind'] in ('message', 'sent', 'friend_request')
                and (r['peer'] != owner or r['kind'] == 'friend_request')
                and (not peer or r['peer'] == peer)
                and (not unread or r['state'] == 'unread')
                and (before is None or r['stamp'] <= int(before))
            ), min(100, max(1, limit))))
            if unread:
                for row in rows:
                    self.state(row['key'], 'seen')
            return rows

    def by_key(self, key):
        with self.store.mutex:
            row = self._index().get(key)
            return row if row and row['account'] == self.account else None

    def sent_to_main(self, message_id, peer, remote):
        with self.store.mutex:
            return next((row for row in self._index().values()
                         if row['account'] == self.account and row['kind'] == 'sent'
                         and row['peer'] == peer and row['remote'] == remote
                         and (row.get('main') or {}).get('message_id', row['key']) == message_id), None)

    def reply_route(self, message_id):
        """Find the original private route, including after an account change."""
        with self.store.mutex:
            row = self._index().get(message_id)
            return (row['account'], row['peer']) if row and row.get('kind') == 'message' else None

    def reply_uncertain(self, request_id, binding):
        """Find an ordinary reply whose local or remote receipt remains unresolved."""
        if not request_id or not binding:
            return False
        account, peer = binding
        with self.store.mutex:
            rows = self._index()
            candidates = (rows[key] for key in self.unconfirmed_keys) if rows is self.rows else rows.values()
            return any(row['account'] == account and row.get('peer') == peer
                       and (row.get('main') or {}).get('request_id') == request_id
                       and row.get('state') in ('unknown', 'pending') for row in candidates)
