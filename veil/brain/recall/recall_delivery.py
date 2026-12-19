"""Commit or roll back the memories surfaced for a chat request."""


class RecallDelivery:
    @property
    def last_context_refs(self):
        return list(self.last_context_kinds)

    @property
    def last_context_kinds(self):
        return {key: kind for _, items in self.last_context_sources.values() for key, kind in items.items()}

    @property
    def last_memory_budget(self):
        return getattr(self, 'last_recall_debug', {}).get('budget')

    def bind_recall_request(self, request_id):
        if self._delivery is not None:
            self._delivery['id'] = self.last_recall_debug['request_id'] = request_id

    def stage_recall_attempt(self, messages, request_id):
        # Alias rendering copies dictionaries but does not add/drop messages.
        receipt = self._delivery
        if receipt and receipt['id'] == request_id:
            receipt['attempt'] = {key: kind for msg in messages
                                  for key, kind in self.last_context_sources.get(id(msg), ('', {}))[1].items()}

    def recall_attempt(self, request_id):
        receipt = self._delivery
        if receipt and receipt['id'] == request_id:
            return list(receipt.get('attempt') or ())

    def receive_recall(self, request_id):
        with self.mutex:
            receipt = self._delivery
            if not receipt or receipt['id'] != request_id:
                return
            seen = receipt['seen']
            for key, kind in receipt.pop('attempt', {}).items():
                if key not in seen:
                    seen[key] = (self.rotation.last.get(key), key not in self.surfaced_ids, kind)
                    self.mark_surfaced((key,))
                    self.rotation.mark((key,))
            self._record_lifecycle(received=list(seen))
            return {key: kind for key, (_, _, kind) in seen.items()}

    def release_recall(self, keys):
        """Ticket 379: these memories count as not shown lately (a regenerated turn, or ones that never reached
        the model), so the next recall may bring them back. Nothing is rewritten."""
        with self.mutex:
            changed = False
            for key in keys or ():
                if key in self.rotation.last:
                    self.rotation.forget(key)
                    changed = True
        if changed:
            self._save_rotation()

    def _record_lifecycle(self, **fields):
        debug = getattr(self, 'last_recall_debug', None)
        lifecycle = debug.get('lifecycle') if isinstance(debug, dict) else None
        if isinstance(lifecycle, dict):
            lifecycle.update(fields)

    def rollback_recall(self, request_id=''):
        """Undo only this undelivered turn's rotation marks and permissions."""
        with self.mutex:
            receipt = self._delivery
            if not receipt or (request_id and receipt['id'] != request_id) or (not request_id and receipt.get('persisted')):
                return False
            self._delivery = None
            for key, (previous, fresh, _) in receipt['seen'].items():
                if fresh:
                    self.surfaced_ids.pop(key, None)
                if previous is None:
                    self.rotation.forget(key)
                else:
                    self.rotation.last[key] = previous
            self._record_lifecycle(delivered=False, rolled_back=True)
        if receipt.get('persisted') and receipt['seen']:
            self._save_rotation()
        return True

    def confirm_delivery(self, request_id=''):
        with self.mutex:
            receipt = self._delivery
            if not receipt or request_id and receipt['id'] != request_id or receipt.get('persisted'):
                return
            receipt['persisted'] = True
            self._record_lifecycle(delivered=True, rolled_back=False)
        if receipt['seen']:
            self._save_rotation()

    def _save_rotation(self):
        try:
            self.store.replace(self.rotation_path, self.rotation.snapshot())
        except Exception as exc:
            # Losing the cooldown after a restart only means a memory may come back sooner.
            self.retrieval_failure('rotation_state', exc)
