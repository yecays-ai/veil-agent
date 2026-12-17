"""Commit or roll back the memories surfaced for a chat request."""


class RecallDelivery:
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

    def rollback_recall(self, request_id=''):
        """Ticket 379: the last recall's cooldown marks are undone, because that turn delivered no reply.

        Ticket 419: a failed/retried turn keeps the last *successfully injected* context available,
        so an immediate follow-up or a retry can still use it.
        P6-S5: verifies request_id ownership per concurrent request, clears pending delivery state,
        removes newly surfaced IDs so undelivered memories never retain edit permission, and always
        restores association state even when the prior association state was None/empty (first-time
        association failure).
        """
        req_id = str(request_id or '').strip()
        need_save = False
        with self.mutex:
            pending_map = self._pending_deliveries
            pending_entry = None
            if req_id:
                if req_id in pending_map:
                    pending_entry = pending_map.pop(req_id)
                elif pending_map:
                    debug = getattr(self, 'last_recall_debug', None)
                    if isinstance(debug, dict):
                        lifecycle = debug.get('lifecycle')
                        if isinstance(lifecycle, dict):
                            lifecycle['rollback_mismatch'] = {
                                'expected': list(pending_map.keys())[-1], 'got': req_id}
                    return False
                else:
                    bound_req = str(getattr(self, '_pending_recall_request_id', '') or '').strip()
                    if bound_req and req_id != bound_req:
                        debug = getattr(self, 'last_recall_debug', None)
                        if isinstance(debug, dict):
                            lifecycle = debug.get('lifecycle')
                            if isinstance(lifecycle, dict):
                                lifecycle['rollback_mismatch'] = {'expected': bound_req, 'got': req_id}
                        return False
            else:
                if '' in pending_map:
                    pending_entry = pending_map.pop('')
                elif pending_map:
                    last_key = list(pending_map.keys())[-1]
                    pending_entry = pending_map.pop(last_key)

            if isinstance(pending_entry, dict):
                marks = pending_entry.get('recall_marks')
                newly_surfaced = list(pending_entry.get('newly_surfaced') or [])
                was_persisted = False
                if str(getattr(self, '_pending_recall_request_id', '') or '').strip() == req_id:
                    self._pending_recall_request_id = ''
                self.last_recall_marks = None
            else:
                marks, self.last_recall_marks = self.last_recall_marks, None
                newly_surfaced = list(getattr(self, '_last_newly_surfaced', []) or [])
                was_persisted = True
                self._pending_recall_request_id = ''
            self._last_newly_surfaced = []

            # Remove edit permission for memories that were only surfaced by this undelivered turn.
            if newly_surfaced and hasattr(self, 'surfaced_ids'):
                if isinstance(self.surfaced_ids, dict):
                    for mid in newly_surfaced:
                        self.surfaced_ids.pop(mid, None)
                elif isinstance(self.surfaced_ids, list):
                    remove_set = set(newly_surfaced)
                    self.surfaced_ids = [mid for mid in self.surfaced_ids if mid not in remove_set]

            debug = getattr(self, 'last_recall_debug', None)
            if isinstance(debug, dict):
                lifecycle = debug.get('lifecycle')
                if isinstance(lifecycle, dict):
                    lifecycle['delivered'] = False
                    lifecycle['rolled_back'] = True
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
        """P6-S5: mark the matching finish_recall() payload as actually delivered to the user.

        Verifies request_id ownership per concurrent request, persists rotation state
        only after confirmed delivery.
        """
        req_id = str(request_id or '').strip()
        with self.mutex:
            pending_map = self._pending_deliveries
            key = req_id if req_id and req_id in pending_map else ''
            if not req_id and pending_map and '' not in pending_map:
                key = next(reversed(pending_map))
            pending = pending_map.pop(key, None)
            if pending is None:
                lifecycle = getattr(self, 'last_recall_debug', {}).get('lifecycle')
                if req_id and pending_map and isinstance(lifecycle, dict):
                    lifecycle['delivery_mismatch'] = {'expected': next(reversed(pending_map)), 'got': req_id}
                return
            if self._pending_recall_request_id in (req_id, key):
                self._pending_recall_request_id = ''
            # Keep last-turn rollback marks for explicit post-delivery regenerate/undo compatibility.
            self.last_recall_marks = pending.get('recall_marks')
            self._last_newly_surfaced = list(pending.get('newly_surfaced') or [])
            debug = getattr(self, 'last_recall_debug', None)
            if isinstance(debug, dict):
                lifecycle = debug.get('lifecycle')
                if isinstance(lifecycle, dict):
                    lifecycle['delivered'] = True
                    lifecycle['rolled_back'] = False
        # Persist rotation only after confirmed delivery.
        self._save_rotation()

    def _save_rotation(self):
        try:
            self.store.replace(self.rotation_path, self.rotation.snapshot())
        except Exception as exc:
            # Losing the cooldown after a restart only means a memory may come back sooner.
            self.retrieval_failure('rotation_state', exc)
