"""Dream's view of the profile and its one atomic relationship edit."""
from veil.brain.content_safety import contains_secret as _contains_secret
from veil.brain.storage.primitives import SOURCE_REF, event_clock_time as _parse_dt, json_fingerprint, norm_text as _norm_text, normalize_paragraphs


def apply_relationship(profile, update, sources=(), status=None, *, if_current=None):
    """Apply a new note or a revision with its retirements in one save."""
    op, retire_ids = {'op': 'add', 'text': update['text']}, []
    if update['kind'] == 'revision':
        replace_id = update['replace_id']
        retire_ids = [r for r in (update.get('retire_ids') or []) if r and r != replace_id]
        op.update(op='replace', id=replace_id, inherit_from=retire_ids)
    if sources:
        op['sources'] = list(sources)
    if status in ('confirmed', 'uncertain') and (sources or op['op'] == 'add'):
        op['status'] = status
    ops = [op, *({'op': 'retire', 'id': ref} for ref in dict.fromkeys(retire_ids))]
    return profile.profile_edit({'section': 'relationship', 'ops': ops}, dream=True, if_current=if_current)


def is_novel_text(candidate_text, existing_texts):
    norm = _norm_text(candidate_text)
    return bool(norm) and not any(_norm_text(old) == norm for old in existing_texts if old)


def expand_sources(refs, mem_by_id, *, section):
    """Keep only verifiable source references; never treat autonomy as user chat."""
    s3_sources = {}
    ev_has_user = {m['event_id']: bool(m['chat_refs']) for m in mem_by_id.values() if m.get('event_id')}
    add = lambda ref: s3_sources.setdefault(ref, None) if SOURCE_REF.fullmatch(ref) else None

    for ref in refs:
        if ref.startswith('autonomy:'):
            continue
        if ref.startswith('chat:'):
            add(ref)
        elif ref.startswith('event:'):
            if section != 'relationship' or ev_has_user.get(ref.split(':', 1)[1]):
                add(ref)
        elif ref.startswith('memory:'):
            mem = mem_by_id.get(ref.split(':', 1)[1])
            if mem:
                if section != 'relationship' or mem['chat_refs']:
                    add(ref)
                    if mem['event_id']:
                        add('event:' + mem['event_id'])
                for cref in mem['chat_refs']:
                    add(cref)
            elif section != 'relationship':
                add(ref)
    return list(s3_sources)[:8]


class DreamApplyMixin:
    def _evidence_current(self, shown, refs):
        """A saved delivery receipt proves what was sent, not what still exists."""
        required = {ref for ref in refs if ref.startswith(('chat:', 'memory:', 'event:'))}
        if not required:
            return True
        ids = [mid for mid, m in shown.items() if 'memory:' + mid in required or 'event:' + m['event_id'] in required
               or required.intersection(m.get('chat_versions', {}))]
        current = self._read_db_memories(ids) if ids else []
        self._source_chats(current)
        verified = set()
        for now in current:
            mid = now['id']
            sent = shown[mid]
            if now['fingerprint'] != sent['fingerprint']:
                continue
            if 'chat_versions' not in sent and (sent.get('chat_refs') or sent.get('ending_evidence') or sent.get('source_chat_id')):
                continue
            versions = sent.get('chat_versions', {})
            if any(now['chat_versions'].get(ref) != version for ref, version in versions.items()):
                continue
            verified.add('memory:' + mid)
            if sent.get('event_id'):
                verified.add('event:' + sent['event_id'])
            verified.update(versions)
        return required <= verified

    def _accept_story(self, shown, story, *, moved_from=None):
        # An event without a reason can inherit the first one from its new stage.
        reasons = {shown['why_remembered']}
        stages = shown['stage_count']
        if moved_from:
            stages += 1
            if not shown['why_remembered']:
                reasons.add(moved_from['why_remembered'])
        for current in self._read_db_memories(shown['id']):
            if (current['event_story'] == normalize_paragraphs(story)
                    and current['stage_count'] == stages and current['why_remembered'] in reasons
                    and all(current[k] == shown[k] for k in ('event_id', 'title', 'meaning', 'importance', 'pinned'))):
                shown.update(fingerprint=current['fingerprint'], revised=True)

    def _apply_outputs(self, parsed, batch, state):
        batch_refs = set(batch['batch_refs'])
        mem_by_id = {m['id']: m for m in (*batch['new_memories'], *batch['anchor_memories'])}
        existing = self._existing_cognition_snapshot()
        batch_seen_texts = [p.strip() for s in ('facts', 'growth') for p in existing[s].split('\n\n') if p.strip()]
        batch_seen_texts.extend(item['text'] for item in existing['relationship_items'])
        summary = {'cognition_updates': [], 'event_moves': [], 'event_revisions': [], 'event_closures': [],
                   'reverify': {'checked': False, 'changed': False}, 'rejected_ungrounded': 0, 'skipped_duplicates': 0}
        profile_changed = False

        if self.profile is not None and hasattr(self.profile, 'reverify_relationship_evidence'):
            try:
                summary['reverify'] = {'checked': True, 'changed': bool(self.profile.reverify_relationship_evidence().get('changed'))}
            except Exception:
                summary['reverify'] = {'checked': False, 'changed': False}

        for op in parsed.get('event_revisions') or []:
            ref = op['memory_ref']
            mem = mem_by_id.get(ref.removeprefix('memory:'))
            if not mem or ref not in batch_refs or not mem.get('event_id'):
                summary['rejected_ungrounded'] += 1
                continue
            events = self._dream_events()
            outcome = 'events_unavailable' if events is None else events.apply_dream_revision(
                mem, op, source_key=f"dream:{batch['batch_key']}:{ref}:{json_fingerprint(op.get('story'))[:16]}",
                if_current=lambda ref=ref: self._evidence_current(mem_by_id, [ref]))
            if outcome == 'revised':
                self._accept_story(mem, op['story'])
            summary['event_revisions'].append({'memory_ref': ref, 'outcome': outcome})

        for upd in sorted(parsed['cognition_updates'], key=lambda it: 0 if it.get('kind') in ('revision', 'rewrite') else 1):
            valid_refs = [r for r in upd['evidence_refs'] if r in batch_refs]
            section, kind, text = upd['section'], upd['kind'], upd['text']
            if not valid_refs or (kind == 'revision' and not upd['replace_id']):
                summary['rejected_ungrounded'] += 1
                continue
            if kind == 'new' and not is_novel_text(text, batch_seen_texts):
                summary['skipped_duplicates'] += 1
                continue
            replace_old = (batch.get('existing_cognition') or {}).get(section, '') if kind == 'rewrite' else ''
            s3_sources = expand_sources(valid_refs, mem_by_id, section=section)
            req_status = 'confirmed' if (section == 'relationship' and upd['claim_status'] == 'evidence_backed' and s3_sources) else 'uncertain'
            entry = {
                'kind': kind, 'section': section, 'text': text, 'replace_old_text': replace_old, 'reason': upd['reason'],
                'evidence_refs': valid_refs, 's3_sources': s3_sources, 'requested_status': req_status,
                'governance_outcome': 'profile_unavailable', 'effective_status': 'not_applied', 'message': '', 'item_id': '',
            }
            if self.profile is not None:
                def is_current(refs=valid_refs):
                    return self._evidence_current(mem_by_id, refs)

                if section == 'relationship':
                    msg, st_label, detail = apply_relationship(
                        self.profile, upd, sources=s3_sources if upd['claim_status'] == 'evidence_backed' else (), status=req_status, if_current=is_current)
                else:
                    idem_key = f"cons:{section}:{kind}:{json_fingerprint([_norm_text(text), _norm_text(replace_old)])[:16]}"
                    msg, st_label, detail = self.profile.rewrite_dream_section(
                        section, replace_old, text, status=req_status, sources=s3_sources, idempotency_key=idem_key, if_current=is_current)
                if detail.get('code') == 'stale_evidence':
                    summary['rejected_ungrounded'] += 1
                    continue
                entry['message'] = str(msg or '')
                if st_label == '成功':
                    batch_seen_texts.append(text)
                    entry['governance_outcome'] = 'accepted'
                    state['totals']['cognition_revised' if kind in ('revision', 'rewrite') else 'cognition_written'] += 1
                    if section == 'relationship':
                        rel = detail.get('item') or {}
                        entry['item_id'] = rel.get('id', '')
                        entry['effective_status'] = 'effective_confirmed' if (rel.get('status') == 'confirmed' and not rel.get('prompt_vetoed')) else 'effective_uncertain'
                    else:
                        entry['effective_status'] = 'effective_learned'
                else:
                    code = detail.get('code')
                    entry['governance_outcome'] = entry['effective_status'] = code if code in ('blocked_sovereignty', 'rejected_budget') else 'rejected'
                    if code == 'blocked_sovereignty':
                        state['totals']['cognition_blocked'] += 1
                    elif kind == 'rewrite' and code == 'conflict_stale':
                        profile_changed = True
            summary['cognition_updates'].append(entry)
        # Moves and closures consume the references used above.
        self._apply_event_ops(parsed, mem_by_id, batch_refs, summary)
        return summary, profile_changed

    def _dream_events(self):
        return self.memory.event_memory() if self.memory is not None else None

    def _apply_event_ops(self, parsed, shown, batch_refs, summary):
        moves, closures = parsed.get('event_moves') or [], parsed.get('event_closures') or []
        if not (moves or closures):
            return
        events = self._dream_events()
        targets = {'event:' + m['event_id']: m for m in shown.values() if m.get('event_id')}
        for op in moves:
            source, target = shown.get(op['memory_ref'].removeprefix('memory:')), targets.get(op['to_event_ref'])
            if not source or not target or op['memory_ref'] not in batch_refs or op['to_event_ref'] not in batch_refs:
                summary['rejected_ungrounded'] += 1
                continue
            story = op.get('story')
            src_at, tgt_at = (_parse_dt(m.get('event_first_at')) for m in (source, target))
            if src_at and tgt_at and src_at < tgt_at:
                outcome = 'would_reverse_timeline'
            elif not story or not source.get('whole') or not target.get('whole') or _contains_secret(story):
                outcome = 'needs_full_revision'
            elif events is None:
                outcome = 'events_unavailable'
            else:
                outcome = events.attach_memory(
                    source['id'], target['event_id'], why='梦境整理：' + op['reason'], story=story, snapshots=(source, target),
                    if_current=lambda op=op: self._evidence_current(shown, (op['memory_ref'], op['to_event_ref'])))
                if outcome in ('moved', 'already'):
                    self._accept_story(target, story, moved_from=source)
            summary['event_moves'].append({'memory_ref': op['memory_ref'], 'to_event_ref': op['to_event_ref'], 'outcome': outcome})
        for op in closures:
            ref, quote = op.get('evidence_ref'), op.get('evidence_quote')
            cited = (next((m for m in shown.values() if 'event:' + m.get('event_id', '') == op['event_ref']
                           and m.get('ending_evidence', {}).get(ref) == quote), None)
                     if isinstance(ref, str) and ref.startswith('chat:') and isinstance(quote, str) and quote.strip() else None)
            if cited is None:
                summary['rejected_ungrounded'] += 1
                continue

            def is_current(cited=cited, ref=ref, quote=quote):
                current = self._read_db_memories(cited['id'])
                self._source_chats(current)
                return any(m['fingerprint'] == cited['fingerprint'] and m['ending_evidence'].get(ref) == quote
                           for m in current)

            summary['event_closures'].append({
                'event_ref': op['event_ref'],
                'outcome': 'events_unavailable' if events is None else events.close_event(cited['event_id'], '梦境整理：' + op['reason'], if_current=is_current),
            })
