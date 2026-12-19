"""Commit or roll back the memories surfaced for a chat request."""


class RecallDelivery:
    def _prepare_recall_delivery(self, request_id):
        """Stage this request's exact visibility and rotation receipt for confirm or rollback."""
        newly_surfaced = [key for key in self.last_context_refs if key not in self.surfaced_ids]
        self.mark_surfaced(self.last_context_refs)
        req_id = str(request_id or getattr(self, '_pending_recall_request_id', '') or '').strip()
        with self.mutex:
            # Ticket 379: remember what each mark replaced, so a turn that delivers nothing can take it back.
            recall_marks = {key: self.rotation.last.get(key) for key in self.last_context_refs}
            self.last_recall_marks = recall_marks
            self.rotation.mark(self.last_context_refs)
            self._last_newly_surfaced = list(newly_surfaced)
            self._pending_recall_request_id = req_id
            pending_map = self._pending_deliveries
            pending_map[req_id] = {'recall_marks': recall_marks, 'newly_surfaced': newly_surfaced}
            while len(pending_map) > 32:
                pending_map.pop(next(iter(pending_map)))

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
        req_id = str(request_id or '').strip()
        with self.mutex:
            pending_map = self._pending_deliveries
            bound = self._pending_recall_request_id
            last_key = next(reversed(pending_map), '')
            if req_id and req_id not in pending_map and (pending_map or (bound and req_id != bound)):
                self._record_lifecycle(rollback_mismatch={'expected': last_key if pending_map else bound,
                                                          'got': req_id})
                return False
            key = req_id or ('' if '' in pending_map else last_key)
            pending_entry = pending_map.pop(key, None)

            if isinstance(pending_entry, dict):
                marks = pending_entry.get('recall_marks')
                newly_surfaced = list(pending_entry.get('newly_surfaced') or [])
                was_persisted = False
                if bound == req_id:
                    self._pending_recall_request_id = ''
                self.last_recall_marks = None
            else:
                marks, self.last_recall_marks = self.last_recall_marks, None
                newly_surfaced = self._last_newly_surfaced
                was_persisted = True
                self._pending_recall_request_id = ''
            self._last_newly_surfaced = []

            # Undo edit permission for memories only surfaced by this turn.
            for mid in newly_surfaced:
                self.surfaced_ids.pop(mid, None)

            self._record_lifecycle(delivered=False, rolled_back=True)
            if marks:
                for key, previous in marks.items():
                    if previous is None:
                        self.rotation.forget(key)
                    else:
                        self.rotation.last.pop(key, None)
                        self.rotation.last[key] = previous
            need_save = bool(was_persisted and marks)
        if need_save:
            self._save_rotation()
        return True

    def confirm_delivery(self, request_id=''):
        """Persist this turn's rotation marks only when delivery is confirmed."""
        req_id = str(request_id or '').strip()
        with self.mutex:
            pending_map = self._pending_deliveries
            key = req_id if req_id and req_id in pending_map else ''
            if not req_id and pending_map and '' not in pending_map:
                key = next(reversed(pending_map))
            pending = pending_map.pop(key, None)
            if pending is None:
                if req_id and pending_map:
                    self._record_lifecycle(delivery_mismatch={'expected': next(reversed(pending_map)), 'got': req_id})
                return
            if self._pending_recall_request_id in (req_id, key):
                self._pending_recall_request_id = ''
            # Keep last-turn rollback marks for explicit post-delivery regenerate/undo compatibility.
            self.last_recall_marks = pending.get('recall_marks')
            self._last_newly_surfaced = list(pending.get('newly_surfaced') or [])
            self._record_lifecycle(delivered=True, rolled_back=False)
        self._save_rotation()

    def _save_rotation(self):
        try:
            self.store.replace(self.rotation_path, self.rotation.snapshot())
        except Exception as exc:
            # Losing the cooldown after a restart only means a memory may come back sooner.
            self.retrieval_failure('rotation_state', exc)
