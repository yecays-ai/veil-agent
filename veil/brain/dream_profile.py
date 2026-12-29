"""Read the evidence Dream can use and check it again when applying its edits."""
import json
from pathlib import Path

from veil.brain.content_safety import contains_secret as _contains_secret
from veil.brain.dream_batch import ongoing_versions, pack_memory
from veil.brain.learned_evidence import current_chat_evidence
from veil.brain.profile_maintenance import ongoing_entries, relationship_entries
from veil.brain.storage.brain_read import dream_version_fields, read_dream_memories
from veil.brain.storage.primitives import (
    SOURCE_REF, event_clock_time as _parse_dt, json_fingerprint, norm_text as _norm_text, normalize_paragraphs,
)
from veil.core.facts import activity_deliveries, activity_note, autonomy_tool_refs
from veil.tools.recorded_tools import recorded_target, recorded_tool_name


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


class DreamProfile:
    def __init__(self, cfg, store, memory, profile):
        self.cfg, self.store = cfg, store
        self.memory, self.profile = memory, profile

    @property
    def db_path(self):
        path = getattr(getattr(self.memory, 'brain_authority', None), 'db_path', None)
        if path:
            return Path(path)
        root = getattr(self.store, 'root', None)
        return Path(root) / self.cfg.id / 'brain.db' if root else None

    def activities(self, refs=None):
        stats = dict.fromkeys(('excluded_unclean', 'excluded_unaudited'), 0)
        rows = self.store.read_incremental(f'{self.cfg.id}/autonomy.jsonl')
        out = []
        for row in activity_deliveries(self.store, self.cfg, rows):
            if not isinstance(row, dict) or not (started := str(row.get('started_at') or '').strip()):
                continue
            if refs is not None and 'autonomy:' + started not in refs:
                continue
            is_retracted = bool(row.get('deleted') or row.get('withdrawn') or row.get('retracted'))
            audit = row.get('output_audit')
            audit_failed = isinstance(audit, dict) and (
                audit.get('clean') is False or bool(isinstance(audit.get('issues'), list) and audit['issues'])
            )
            if is_retracted or audit_failed:
                stats['excluded_unclean'] += 1
                continue
            decision, result = activity_note(row), str(row.get('result') or '').strip()
            focus, next_step = str(row.get('current_focus') or '').strip(), str(row.get('next_step') or '').strip()
            tools = [t for t in row.get('tools') or [] if isinstance(t, dict) and t.get('tool')]
            ok_tools = [{'tool': recorded_tool_name(t), 'path': str(recorded_target(t, t.get('path')) or ''),
                         'state': '成功', **autonomy_tool_refs(t)} for t in tools if t.get('state') == '成功']
            lab_changed = list(row.get('lab_files_changed') or [])
            if not (ok_tools or lab_changed or decision or focus):
                stats['excluded_unaudited'] += 1
                continue
            item = dict(id='autonomy:' + started, started_at=started, result=result, decision=decision,
                        focus=focus, next_step=next_step, ok_tools=ok_tools, lab_files_changed=lab_changed)
            item['fingerprint'] = json_fingerprint(item)[:24]
            item['legacy'] = json_fingerprint([started, result, decision[:120], min(6, len(ok_tools)),
                                                [str(p)[:100] for p in lab_changed[:6]]])[:16]
            out.append(item)
        return list({row['id']: row for row in out}.values()), stats

    def memories(self, memory_id=None):
        return read_dream_memories(self.db_path, memory_id)

    def events(self):
        return self.memory.event_memory() if self.memory is not None else None

    def lookup(self, name, args, batch, limit):
        from veil.brain.memory_lookup import MemoryLookup
        from veil.chat.chat_search import search_chat
        from veil.core.agent_types import user_name

        if not isinstance(args, dict):
            raise ValueError('Expected a JSON object.')
        if name == 'dig_back':
            mid = args.get('message_id')
            saved = self._chats({mid} if mid else None)
            if mid:
                if mid not in saved:
                    return 'No visible message.'
                text = saved[mid]['text']
                if not _contains_secret(text):
                    ref = 'chat:' + mid
                    batch.setdefault('checked', {})[ref] = json_fingerprint(text)
                    batch['batch_refs'].append(ref)
                return text
            rows = [dict(row, message_id=key, content=row['text']) for key, row in saved.items()]
            return search_chat(rows, args.get('keywords'), args.get('since'), args.get('until'),
                               limit=limit, reader=user_name(self.cfg))[0]
        if name == 'my_log':
            items, _ = self.activities()
            term = args['query'].strip().casefold() if isinstance(args.get('query'), str) else ''
            if not term:
                return 'Give a date, keyword or activity ID.'
            matches = [i for i in items if term in str(i).casefold() and not _contains_secret(i)]
            result = json.dumps(matches, ensure_ascii=False)
            if len(result.encode()) > limit and len(matches) > 1:
                return 'Narrow the search by date or ID: ' + ', '.join(i['id'] for i in matches)[:limit]
            for item in matches:
                batch.setdefault('checked', {})[item['id']] = item['fingerprint']
                batch['batch_refs'].append(item['id'])
            return result
        if name == 'recall':
            from veil.brain.recall.brain_retrieval import search_rows
            rows, _ = search_rows(self.db_path, args['query'])
            return json.dumps([{'memory_id': r['id'], 'title': r['title']} for r in rows], ensure_ascii=False)
        if name == 'mem_shelf':
            return MemoryLookup(self.memory).catalog(args, limit)[0]
        if name != 'read_memory' or not isinstance(args.get('memory_id'), str):
            raise ValueError('Unknown read tool or missing memory ID.')
        mid = args['memory_id']
        rows = self.memories(mid)
        self.source_chats(rows)
        result, status, _ = MemoryLookup(self.memory).read(args, limit, mark_seen=False)
        if status == '成功' and rows and not _contains_secret(result):
            item = rows[0]
            if all(m['id'] != mid for m in batch['new_memories'] + batch['anchor_memories']):
                batch['anchor_memories'].append(dict(item, whole=False))
                batch['batch_refs'].append('memory:' + mid)
        return result

    def snapshot(self):
        snap = {'facts': '', 'growth': '', 'section_capacity': {}, 'lan_text': {}, 'relationship_items': [], 'ongoing_items': []}
        if self.profile is None:
            return snap
        try:
            data = self.profile.read()
            budgets = self.profile.section_budget_status(data)['sections']
        except Exception:
            return snap
        for section in ('facts', 'growth'):
            snap[section] = data[section]['text']
            snap['lan_text'][section] = list(data[section].get('lan_text') or [])
        snap['section_capacity'] = {key: {k: budgets[key][k] for k in ('remaining_bytes', 'degraded')}
                                    for key in ('facts', 'growth', 'relationship')}
        snap['relationship_items'] = relationship_entries(data['relationship']['items'])
        snap['ongoing_items'] = ongoing_entries(data['ongoing']['items'])
        return snap

    def _chats(self, ids):
        if not self.profile:
            return {}
        saved = self.profile.chat_index(self.profile.root / 'chat.jsonl', ids=ids, roles=('user', 'assistant'))
        if saved is None:
            raise OSError('Chat evidence unavailable')
        return saved

    def source_chats(self, memories):
        """Only expose chat links whose stored quote still matches its visible original."""
        ids = {ref[5:] for m in memories for ref in m.get('chat_quotes', {})}
        saved, limit = {}, None
        if ids and self.profile:
            saved = self._chats(ids)
            if events := self.events():
                limit = events.settings['evidence_chars']
        sources = {}
        for m in memories:
            quotes = m.pop('chat_quotes', {})
            saved_at = m.pop('revision_at', None) or m.get('created')
            revision_ending = m.pop('revision_ending', False)
            if revision_ending:
                # A missing last line cannot promote an earlier quote to closing evidence.
                m['chat_refs'] = list(reversed(quotes))
                m['source_chat_id'] = next((r[5:] for r in m['chat_refs']
                                            if saved.get(r[5:], {}).get('role') != 'assistant'), None)
            versions = {}
            source = 'chat:' + (m.get('source_chat_id') or '')
            ending = m.get('ending_evidence', {})
            for ref in set(m['chat_refs']) | set(ending) | {source}:
                row, quote = saved.get(ref[5:]), quotes.get(ref)
                if current_chat_evidence(row, quote, saved_at, limit) and not _contains_secret(row['text']):
                    versions[ref] = json_fingerprint(row['text'])
            m['chat_refs'] = [ref for ref in m['chat_refs'] if ref in versions]
            if revision_ending and source in versions:
                ending = {source: ' '.join(saved[source[5:]]['text'].split())}
            m['ending_evidence'] = {ref: q for ref, q in ending.items()
                                    if ref in versions and ' '.join(q.split()) == ' '.join(saved[ref[5:]]['text'].split())}
            m['chat_versions'] = {k: versions[k] for k in set(m['chat_refs']) | set(m['ending_evidence']) | {source} if k in versions}
            m['legacy'] = m['fingerprint']
            if source in versions:
                row = saved[source[5:]]
                sources[m['id']] = {'ref': source, 'text': row['text'], 'time': row['time']}
            m['fingerprint'] = json_fingerprint([pack_memory(m), m['chat_versions'], sources.get(m['id'])])[:24]
        return sources

    def _evidence_current(self, shown, refs):
        """A saved delivery receipt proves what was sent, not what still exists."""
        required = {ref for ref in refs if ref.startswith(('chat:', 'memory:', 'event:'))}
        if not required:
            return True
        ids = [mid for mid, m in shown.items() if 'memory:' + mid in required or 'event:' + m['event_id'] in required
               or required.intersection(m.get('chat_versions', {}))]
        current = self.memories(ids) if ids else []
        self.source_chats(current)
        verified = set()
        for now in current:
            mid = now['id']
            sent = shown[mid]
            if sent['fingerprint'] not in (now['fingerprint'], now['legacy']):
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
        rows = self.memories(shown['id'])
        self.source_chats(rows)
        for current in rows:
            if current['event_story'] != normalize_paragraphs(story):
                continue
            expected = shown
            if moved_from:
                expected = dict(shown, stage_count=shown['stage_count'] + 1)
                # The first stage with a reason supplies it when the card had none.
                if not shown['why_remembered'] and current['why_remembered']:
                    expected['why_remembered'] = moved_from['why_remembered']
            if dream_version_fields(current) == dream_version_fields(expected):
                shown.update(fingerprint=current['fingerprint'], revised=True)

    def _revise_stories(self, revisions, batch, mem_by_id, summary):
        for op in revisions:
            ref = op['memory_ref']
            mem = mem_by_id.get(ref.removeprefix('memory:'))
            if not mem or ref not in batch['batch_refs'] or not mem.get('event_id'):
                summary['rejected_ungrounded'] += 1
                continue
            events = self.events()
            outcome = 'events_unavailable' if events is None else events.apply_dream_revision(
                mem, op, source_key=f"dream:{batch['batch_key']}:{ref}:{json_fingerprint(op.get('story'))[:16]}",
                if_current=lambda ref=ref: self._evidence_current(mem_by_id, [ref]))
            if outcome == 'revised':
                self._accept_story(mem, op['story'])
            summary['event_revisions'].append({'memory_ref': ref, 'outcome': outcome})

    def _write_cognition(self, update, entry, mem_by_id, batch):
        def is_current(data):
            refs = set(entry['evidence_refs'])
            checked = batch.get('checked', {})
            chats = {ref for ref in refs & checked.keys() if ref.startswith('chat:')}
            if chats:
                rows = self._chats({ref[5:] for ref in chats})
                if any(ref[5:] not in rows or json_fingerprint(rows[ref[5:]]['text']) != checked[ref] for ref in chats):
                    return False
                refs -= chats
            ongoing = [ref for ref in refs if ref.startswith('ongoing:')]
            if ongoing:
                current = ongoing_versions(ongoing_entries(data['ongoing']['items']))
                sent = batch.get('ongoing_versions', {})
                if any(ref not in current or current[ref] != sent.get(ref) for ref in ongoing):
                    return False
            wakes = {ref for ref in refs if ref.startswith('autonomy:')}
            if wakes:
                active, _ = self.activities(wakes)
                sent = {**checked, **{i['id']: i['fingerprint'] for i in batch['autonomy_items']}}
                if {i['id'] for i in active if sent.get(i['id']) in (i['fingerprint'], i['legacy'])} != wakes:
                    return False
            return self._evidence_current(mem_by_id, refs)

        section = update['section']
        sources, status = entry['s3_sources'], entry['requested_status']
        if section == 'relationship':
            return apply_relationship(self.profile, update, sources=sources if status == 'confirmed' else (),
                                      status=status, if_current=is_current)
        text, old = update['text'], entry['replace_old_text']
        key = f"cons:{section}:{update['kind']}:{json_fingerprint([_norm_text(text), _norm_text(old)])[:16]}"
        return self.profile.rewrite_dream_section(
            section, old, text, status=status, sources=sources, idempotency_key=key, if_current=is_current)

    def apply(self, parsed, batch, *, totals):
        batch_refs = set(batch['batch_refs'])
        mem_by_id = {m['id']: m for m in (*batch['new_memories'], *batch['anchor_memories'])}
        existing = self.snapshot()
        batch_seen_texts = [p.strip() for s in ('facts', 'growth') for p in existing[s].split('\n\n') if p.strip()]
        batch_seen_texts.extend(item['text'] for item in existing['relationship_items'])
        summary = {'cognition_updates': [], 'event_moves': [], 'event_revisions': [], 'event_closures': [],
                   'reverify': {'checked': False, 'changed': False}, 'rejected_ungrounded': 0, 'skipped_duplicates': 0}
        profile_changed = False

        if hasattr(self.profile, 'reverify_relationship_evidence'):
            try:
                summary['reverify'] = {'checked': True, 'changed': bool(self.profile.reverify_relationship_evidence().get('changed'))}
            except Exception as exc:
                summary['reverify']['error'] = type(exc).__name__

        self._revise_stories(parsed.get('event_revisions') or [], batch, mem_by_id, summary)
        for upd in sorted(parsed['cognition_updates'], key=lambda it: it.get('kind') not in ('revision', 'rewrite')):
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
            if self.profile is None:
                summary['cognition_updates'].append(entry)
                continue
            msg, st_label, detail = self._write_cognition(upd, entry, mem_by_id, batch)
            if detail.get('code') == 'stale_evidence':
                summary['rejected_ungrounded'] += 1
                continue
            entry['message'] = str(msg or '')
            if st_label == '成功':
                batch_seen_texts.append(text)
                entry['governance_outcome'] = 'accepted'
                totals['cognition_revised' if kind in ('revision', 'rewrite') else 'cognition_written'] += 1
                if section == 'relationship':
                    rel = detail.get('item') or {}
                    entry['item_id'] = rel.get('id', '')
                    confirmed = rel.get('status') == 'confirmed' and not rel.get('prompt_vetoed')
                    entry['effective_status'] = 'effective_confirmed' if confirmed else 'effective_uncertain'
                else:
                    entry['effective_status'] = 'effective_learned'
            else:
                code = detail.get('code')
                entry['governance_outcome'] = entry['effective_status'] = code if code in ('blocked_sovereignty', 'rejected_budget') else 'rejected'
                if code == 'blocked_sovereignty':
                    totals['cognition_blocked'] += 1
                elif kind == 'rewrite' and code == 'conflict_stale':
                    profile_changed = True
            summary['cognition_updates'].append(entry)
        # Moves and closures consume the references used above.
        self._apply_event_ops(parsed, mem_by_id, batch_refs, summary)
        return summary, profile_changed

    def _apply_event_ops(self, parsed, shown, batch_refs, summary):
        moves, closures = parsed.get('event_moves') or [], parsed.get('event_closures') or []
        if not (moves or closures):
            return
        events = self.events()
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
            cited = targets.get(op['event_ref'])
            if (not cited or not isinstance(ref, str) or not ref.startswith('chat:') or not isinstance(quote, str)
                    or not quote.strip() or cited.get('ending_evidence', {}).get(ref) != quote):
                summary['rejected_ungrounded'] += 1
                continue

            def is_current(cited=cited, ref=ref, quote=quote):
                current = self.memories(cited['id'])
                self.source_chats(current)
                return any(m['fingerprint'] == cited['fingerprint'] and m['ending_evidence'].get(ref) == quote
                           for m in current)

            summary['event_closures'].append({
                'event_ref': op['event_ref'],
                'outcome': 'events_unavailable' if events is None else events.close_event(cited['event_id'], '梦境整理：' + op['reason'], if_current=is_current),
            })
