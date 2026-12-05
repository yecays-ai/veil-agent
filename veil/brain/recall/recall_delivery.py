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
            pending_map = getattr(self, '_pending_deliveries', None)
            if not isinstance(pending_map, dict):
                pending_map = {}
                self._pending_deliveries = pending_map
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
                prev_injected = list(pending_entry.get('previous_injected_refs') or [])
                was_persisted = bool(pending_entry.get('persisted', False))
                if self._pending_delivery is pending_entry:
                    self._pending_delivery = None
                if str(getattr(self, '_pending_recall_request_id', '') or '').strip() == req_id:
                    self._pending_recall_request_id = ''
                self.last_recall_marks = None
            else:
                marks, self.last_recall_marks = self.last_recall_marks, None
                newly_surfaced = list(getattr(self, '_last_newly_surfaced', []) or [])
                prev_injected = list(getattr(self, '_previous_injected_refs', []) or [])
                was_persisted = True
                self._pending_delivery = None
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
            self.last_injected_refs = prev_injected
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

    def confirm_delivery(self, request_id='', session_key='', regenerated=False, activation=True):
        """P6-S5: mark the matching finish_recall() payload as actually delivered to the user.

        Verifies request_id ownership per concurrent request, persists rotation state
        only after confirmed delivery, and separates retrieved / judged / injected / delivered /
        effective_used (S6 activity reinforcement) so budget drops, cancellations, failures,
        crashes, and mismatched requests never persist state or fire delivery consumers.

        P6-S6-1: the same confirmed event feeds MemoryWeights.apply_delivery() exactly once per
        (request_id, memory_id). A regenerated reply is a real exposure but must not count as a new
        reinforcement, so it is passed through as such instead of being silently counted twice.
        activation=False keeps S5's cooldown persistence but skips S6-1 accounting when the
        autonomy reply was internal and never shown to Lan.
        """
        req_id = str(request_id or '').strip()
        with self.mutex:
            pending_map = getattr(self, '_pending_deliveries', None)
            if not isinstance(pending_map, dict):
                pending_map = {}
                self._pending_deliveries = pending_map
            pending = None
            if req_id:
                pending = pending_map.pop(req_id, None)
                if pending is None and '' in pending_map:
                    pending = pending_map.pop('')
                if pending is None:
                    if pending_map:
                        debug = getattr(self, 'last_recall_debug', None)
                        if isinstance(debug, dict):
                            lifecycle = debug.get('lifecycle')
                            if isinstance(lifecycle, dict):
                                lifecycle['delivery_mismatch'] = {
                                    'expected': list(pending_map.keys())[-1], 'got': req_id}
                    return None
            else:
                if '' in pending_map:
                    pending = pending_map.pop('')
                elif pending_map:
                    pending = pending_map.pop(list(pending_map.keys())[-1])
                else:
                    pending = getattr(self, '_pending_delivery', None)
                    if not isinstance(pending, dict):
                        return None
            if self._pending_delivery is pending:
                self._pending_delivery = None
            bound_req = str(pending.get('request_id') or '').strip()
            if str(getattr(self, '_pending_recall_request_id', '') or '').strip() == (req_id or bound_req):
                self._pending_recall_request_id = ''
            pending['persisted'] = True
            # Keep last-turn rollback marks for explicit post-delivery regenerate/undo compatibility.
            self.last_recall_marks = pending.get('recall_marks')
            self._last_newly_surfaced = list(pending.get('newly_surfaced') or [])
            event = {
                'request_id': req_id or bound_req,
                'turn': pending.get('turn', self.rotation.turn),
                'time': self.budget.clock() if getattr(self, 'budget', None) else '',
                'injected_ids': list(pending.get('injected_ids') or []),
                'opening_ids': list(pending.get('opening_ids') or []),
                'relevant_ids': list(pending.get('relevant_ids') or []),
                'association_ids': list(pending.get('association_ids') or []),
                'carried_ids': list(pending.get('carried_ids') or []),
                'delivered': True,
                'effective_used': None,
                'session_key': str(session_key or ''),
                'regenerated': bool(regenerated),
            }
            self.last_delivered_recall = event
            debug = getattr(self, 'last_recall_debug', None)
            if isinstance(debug, dict):
                lifecycle = debug.get('lifecycle')
                if isinstance(lifecycle, dict):
                    lifecycle['delivered'] = True
                    lifecycle['rolled_back'] = False
            listeners = list(getattr(self, 'delivery_listeners', None) or [])
        # P6-S6-1: one confirmed delivery is the only input to activation/reinforcement. Run the
        # derived-state writes outside self.mutex (SQLite I/O must not serialize other turns), and
        # record a failure in the turn diagnostic instead of failing the confirmed delivery.
        weights = getattr(self, 'weights', None)
        if weights is not None and not activation:
            event['activity'] = {'status': 'skipped', 'reason': 'not_user_visible'}
            self.last_delivered_recall = event
        elif weights is not None:
            try:
                activity = weights.apply_delivery({'request_id': event['request_id'],
                                                   'injected_ids': event['injected_ids'],
                                                   'opening_ids': event['opening_ids'],
                                                   'association_ids': event['association_ids'],
                                                   'carried_ids': event['carried_ids'],
                                                   'session_key': event['session_key'],
                                                   'regenerated': event['regenerated']})
            except Exception as exc:
                activity = {'status': 'error', 'reason': type(exc).__name__}
            event['activity'] = activity
            self.last_delivered_recall = event
            with self.mutex:
                debug = getattr(self, 'last_recall_debug', None)
                if isinstance(debug, dict):
                    lifecycle = debug.get('lifecycle')
                    if isinstance(lifecycle, dict):
                        lifecycle['effective_used'] = list(activity.get('counted_ids') or [])
                        lifecycle['activity'] = {
                            'status': activity.get('status'),
                            'counted': len(activity.get('counted_ids') or []),
                            'duplicates': len(activity.get('duplicate_ids') or []),
                            'proposals': len(activity.get('proposals') or []),
                            'reason': activity.get('reason') or '',
                        }
        # Persist rotation only after confirmed delivery.
        self._save_rotation()
        for listener in listeners:
            try:
                listener(dict(event))
            except Exception:
                pass
        return event

    def _save_rotation(self):
        try:
            self.store.replace(self.rotation_path, self.rotation.snapshot())
        except Exception as exc:
            # Losing the cooldown after a restart only means a memory may come back sooner.
            self.retrieval_failure('rotation_state', exc)
