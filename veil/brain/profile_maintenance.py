"""On-demand profile maintenance: a full editable manifest and one atomic multi-entry save.

Peter reads the manifest when he decides to tidy; it is never injected into every request.
The manifest reports facts, permissions, provenance and capacity, never a "mergeable" score.
"""
import hashlib
import json
import re
import uuid
from collections import Counter
from copy import deepcopy

from veil.brain.learned_evidence import ALL_SECTIONS, SECTIONS, SOURCE_RANK
from veil.brain.memory_tool_protocol import turn_provenance
from veil.brain.storage.primitives import json_fingerprint
from veil.brain.storage.primitives import norm_text as _norm_text
from veil.core.agent_types import UserError, identity_text, now, user_name

EDIT_SECTIONS = ('facts', 'growth', 'relationship')
_ITEM_LIVE_STATUSES = {'ongoing': ('active', 'uncertain'), 'relationship': ('confirmed', 'uncertain')}


def _paragraphs(text):
    return [part.strip() for part in re.split(r'\n[ \t]*\n', str(text or '')) if part.strip()]


def _veto_key(text):
    # An owner removed a whole entry, not every later sentence that quotes it.
    return _norm_text(text).rstrip('.!?。！？;；')


def _owner_vetoes(data):
    return {_veto_key(row['text']) for section in ALL_SECTIONS
            for row in data[section].get('vetoed', ()) if isinstance(row, dict) and row.get('text')}


def _veto_text(block, text, now, reason, item_id=None):
    norm = _veto_key(text)
    if not norm:
        return
    rows = block.setdefault('vetoed', [])
    if not any(isinstance(v, dict) and _veto_key(v.get('text')) == norm for v in rows):
        rows.append({'id': item_id, 'text': text, 'vetoed_at': now, 'reason': reason})


def _lift_exact_veto(block, text):
    key = _veto_key(text)
    if rows := block.get('vetoed'):
        block['vetoed'] = [r for r in rows if not (isinstance(r, dict) and _veto_key(r.get('text')) == key)]


def _sha(text):
    return hashlib.sha256(str(text).encode('utf-8')).hexdigest()[:10]


def _bytes(value):
    return len(str(value or '').encode('utf-8'))


def _full_section(section, before_bytes, after_bytes, limit, tool='jot_about_lan'):
    return (f'{section} is full: {before_bytes} of {limit} UTF-8 bytes used; this write would reach {after_bytes}. '
            f'Nothing was changed. The {section} limit is {limit} UTF-8 bytes; merge, shorten or retire existing text with {tool} first. Other sections are unaffected.')


def _owned_paragraphs(lan_text, counts):
    return Counter(part for part in (lan_text or []) if isinstance(part, str)) & counts


def preserved_lan_text(old_text, new_text, old_lan):
    """Paragraphs Lan wrote keep their authorship when she saves a whole section."""
    remaining = Counter(_paragraphs(old_text))
    mine = _owned_paragraphs(old_lan, remaining)
    result = []
    for part in _paragraphs(new_text):
        if remaining.get(part, 0) > 0:
            remaining[part] -= 1
            if mine[part]:
                result.append(part)
                mine[part] -= 1
        else:
            result.append(part)
    return result


def _entry(eid, text, author, *, sources, requires_approval, **extra):
    return {'id': eid, 'text': text, 'author': author, 'sources': list(sources), 'bytes': _bytes(text),
            'requires_approval': requires_approval, **extra}


def set_paragraphs(block, section, paragraphs):
    block['text'] = '\n\n'.join(text for text, _ in paragraphs)
    block['citations'] = {f'{section}:{i}:{_sha(text)}': refs
                          for i, (text, refs) in enumerate(paragraphs, 1) if refs}


def text_entries(section, block):
    paragraphs = _paragraphs(block.get('text'))
    totals = Counter(paragraphs)
    lan = _owned_paragraphs(block.get('lan_text'), totals)
    rows = []
    for index, text in enumerate(paragraphs, 1):
        author = 'character' if not lan[text] else 'user' if lan[text] >= totals[text] else 'unknown'
        key = f'{section}:{index}:{_sha(text)}'
        rows.append(_entry(key, text, author, sources=block.get('citations', {}).get(key, {}),
                           requires_approval=bool(lan[text])))
    return rows


def manifest_entries(section, block):
    if section in SECTIONS:
        return text_entries(section, block)
    rows = []
    for item in block['items']:
        if item['status'] not in _ITEM_LIVE_STATUSES[section]:
            continue
        if section == 'relationship':
            locked, source = bool(item.get('locked')), item['source']
            author = item.get('authored_by') or ('user' if source == 'user' else 'character')
            protected = source == 'user' and not locked
            extra = {'locked': locked, 'source': source}
            if item.get('missing_refs'):
                extra['missing_refs'] = item['missing_refs']
        else:
            author = 'user' if item.get('lan_text') else 'character'
            protected = bool(item.get('lan_text') or item.get('lan_completed'))
            extra = {}
        rows.append(_entry(item['id'], item['text'], author, status=item['status'],
                           sources=item.get('sources', []), requires_approval=protected, **extra))
    return rows


def format_ongoing_history(items, status, offset=0):
    rows = [item for item in items if status == 'all' or item['status'] == status]
    if not rows:
        return f'No {status} ongoing items.'
    if offset >= len(rows):
        return f'No {status} ongoing items at offset {offset}.'
    lines, used = [], 0
    for item in rows[offset:]:
        when = item.get('completed_at', '')
        stamp = f" (completed {when[:16].replace('T', ' ')})" if item['status'] == 'completed' and isinstance(when, str) and when else ''
        marks = [t for t, f in (('written by the user', item.get('lan_text')), ('completed by the user', item.get('lan_completed'))) if f]
        line = f"- {item['id']}{stamp}: {item['text'].strip()}" + (f" [{'; '.join(marks)}]" if marks else '')
        if item.get('sources'):
            line += ' [' + ', '.join(item['sources']) + ']'
        size = _bytes(line) + 1
        if lines and used + size > 3000:
            break
        lines.append(line)
        used += size
    end = offset + len(lines)
    header = f'{len(rows)} {status} ongoing item(s); showing {offset + 1}–{end}.'
    if end < len(rows):
        header += f' Call ongoing with action=list, status={status}, offset={end} to continue.'
    return '\n'.join([header, *lines])


class ProfileMaintenance:
    def _automatic_write_error(self, data, text, *, source='character', previous=None):
        if previous and (previous.get('locked') or previous.get('source') == 'user'):
            return 'This cognition is locked or owned by the user; nothing was changed.'
        key = _veto_key(text)
        if key in _owner_vetoes(data):
            return identity_text('This entry was vetoed by {user_name}; nothing was changed.', self.cfg)
        if any(row is not previous and row['status'] != 'outdated'
               and (row.get('locked') or SOURCE_RANK[row['source']] > SOURCE_RANK[source])
               and _veto_key(row['text']) == key for row in data['relationship']['items']):
            return 'An identical locked or higher-priority relationship entry already exists; nothing was changed.'
        return None

    def _section_bytes(self, data, section):
        if section in SECTIONS:
            return _bytes((data.get(section) or {}).get('text', ''))
        if section in _ITEM_LIVE_STATUSES:
            live = _ITEM_LIVE_STATUSES[section]
            return sum(_bytes(it.get('text', '')) for it in ((data.get(section) or {}).get('items') or [])
                       if isinstance(it, dict) and it.get('status') in live)
        return 0

    def section_budget_status(self, data=None):
        data = self.read() if data is None else data
        sections, degraded, total_used = {}, [], 0
        for sec in ALL_SECTIONS:
            used, limit = self._section_bytes(data, sec), self.section_budgets[sec]
            over = max(0, used - limit)
            if over:
                degraded.append(sec)
            total_used += used
            sections[sec] = {'used_bytes': used, 'max_bytes': limit, 'remaining_bytes': max(0, limit - used),
                             'over_bytes': over, 'degraded': bool(over)}
        return {'sections': sections, 'used_bytes': total_used, 'max_bytes': self.max_bytes,
                'degraded_sections': degraded, 'capacity_degraded': bool(degraded)}

    def _check_section_budget(self, data, section, before_bytes=None):
        after, limit = self._section_bytes(data, section), self.section_budgets[section]
        if after <= limit or (before_bytes is not None and after <= before_bytes):
            return
        over = after - limit
        raise UserError(f'{section} 分区超出独立上限 {over} 字节（当前 {after} / {limit} B）；没有保存。'
                        f'请精简 {section} 分区至少 {over} 字节，其他分区不受影响。')

    # ---------------------------------------------------------------- read

    def profile_manifest(self, args=None):
        section = (args if isinstance(args, dict) else {}).get('section')
        if section is not None and section not in ALL_SECTIONS:
            return 'section must be facts, growth, relationship or ongoing.', '被拒绝', 'profile_sheet'
        try:
            data = self.read()
        except UserError as exc:
            return str(exc), '被拒绝', 'profile_sheet'
        sections = {}
        for name in ([section] if section else ALL_SECTIONS):
            block = data[name]
            limit, used = self.section_budgets[name], self._section_bytes(data, name)
            sections[name] = {
                'used_bytes': used, 'max_bytes': limit, 'remaining_bytes': max(0, limit - used),
                'updated_at': block.get('updated_at', ''), 'entries': manifest_entries(name, block),
            }
        versions = (turn_provenance.get() or {}).get('profile_versions', {})
        versions.update({k: v['updated_at'] for k, v in sections.items()})
        return json.dumps({'sections': sections}, ensure_ascii=False, separators=(',', ':')), '成功', 'profile_sheet'

    # ---------------------------------------------------------------- write

    def save_ongoing(self, items, expected_updated_at=None, force=False):
        if not isinstance(items, list):
            raise UserError('ongoing 必须是条目列表。')
        with self._manual_save('ongoing', expected_updated_at, force) as (data, block, stamp):
            self._validate_items('ongoing', items)
            stored = {it['id']: it for it in block['items']}
            revised = {it['id']: dict(it) for it in items}
            for item_id, previous in stored.items():
                item = revised.get(item_id)
                if item is None or item['text'] != previous['text']:
                    _veto_text(block, previous['text'], stamp, 'lan_edited' if item else 'lan_deleted', item_id)
            for item_id, item in revised.items():
                previous = stored.get(item_id, {})
                if item['text'] != previous.get('text'):
                    item['lan_text'] = True
                    _lift_exact_veto(block, item['text'])
                else:
                    if previous.get('lan_text'):
                        item['lan_text'] = True
                    if previous.get('citations'):
                        item.update(citations=previous['citations'], sources=previous['sources'])
                if item['status'] == 'completed':
                    if previous.get('status') != 'completed' or previous.get('lan_completed'):
                        item['lan_completed'] = True
                    if not isinstance(item.get('completed_at'), str):
                        item['completed_at'] = stamp
                else:
                    item.pop('lan_completed', None)
            block['items'] = list(revised.values())
        return data

    def _apply_ongoing_mutation(self, data, block, action, args, sources, stamp, *, approval_preview, approved_base):
        items = block['items']
        text, item_id = args.get('text'), args.get('id')
        if action == 'add':
            if not isinstance(text, str) or not text.strip():
                return None, ('text must be a non-empty string.', '被拒绝', 'ongoing')
            if error := self._automatic_write_error(data, text.strip()):
                return None, (error, '被拒绝', 'ongoing')
            item = {
                'id': uuid.uuid4().hex[:12],
                'text': text.strip(),
                'status': 'active',
                'sources': sources,
                'created_at': stamp,
                'updated_at': stamp,
                'last_verified_at': stamp,
            }
            items.append(item)
            return (item, f'Added ongoing {item["id"]}.'), None

        if action not in ('update', 'complete', 'reopen'):
            return None, ('action must be add, update, complete, reopen or list.', '被拒绝', 'ongoing')
        if not isinstance(item_id, str) or not item_id:
            return None, ('id is required for this action.', '被拒绝', 'ongoing')
        item = next((row for row in items if row['id'] == item_id), None)
        if item is None:
            return None, (f'No ongoing item with id {item_id}.', '被拒绝', 'ongoing')

        status = 'active' if action == 'reopen' else (args.get('status') if action == 'update' else None)
        if status is not None and status not in ('active', 'uncertain'):
            return None, ('Use complete to finish an item.', '被拒绝', 'ongoing')
        if action == 'update' and text is None and not sources and not status:
            return None, ('Pass text, sources or status.', '被拒绝', 'ongoing')
        if action == 'update' and text is not None and (not isinstance(text, str) or not text.strip()):
            return None, ('text must be a non-empty string.', '被拒绝', 'ongoing')

        old = item['text']
        new = text.strip() if action == 'update' and text else old
        if (new != old or status) and (error := self._automatic_write_error(data, new)):
            return None, (error, '被拒绝', 'ongoing')
        needs_approval = approved_base is None and (
            (new != old and item.get('lan_text')) or (status and item.get('lan_completed'))
        )
        if needs_approval:
            if not approval_preview:
                return None, ('User approval required.', '被拒绝', 'ongoing')
            return None, {
                'base': json_fingerprint(block),
                'summary': f'{action} {item_id}',
                'diff': f"{item['status']}: {old} -> {status or item['status']}: {new}",
            }
        item['text'] = new
        if status:
            item['status'] = status
            item.pop('completed_at', None)
            item.pop('lan_completed', None)
        elif action == 'complete':
            item.update(status='completed', completed_at=stamp)
        item['updated_at'] = stamp
        return (item, f'Ongoing {item_id} is now {item["status"]}.'), None

    def _invoke_ongoing(self, args, operation_id=None, *, approval_preview=False, approved_base=None):
        action = args.get('action')
        sources = args.get('sources', [])
        if not isinstance(sources, list) or not all(isinstance(s, str) for s in sources):
            return 'sources must be a list of strings.', '被拒绝', 'ongoing'
        if action == 'list':
            return self._list_ongoing(args)
        with self.lock:
            data = self.read()
            key, fingerprint = self._operation_identity('ongoing_update', args, operation_id)
            if (replayed := self._idempotent_result(data, key, fingerprint)) is not None:
                return self._ongoing_receipt(data, replayed)
            seen = (turn_provenance.get() or {}).get('profile_versions', {})
            block = data['ongoing']
            if (
                ('ongoing' in seen and block.get('updated_at', '') != seen['ongoing'])
                or (approved_base is not None and approved_base != json_fingerprint(block))
            ):
                return 'The section changed after you read it. Nothing was changed; read profile_sheet again.', '被拒绝', 'ongoing'
            try:
                versions = self._citation_versions(sources, completing=action == 'complete')
            except (UserError, OSError, ValueError) as exc:
                return str(exc), '被拒绝', 'ongoing'
            before = deepcopy(data)
            before_bytes = self._section_bytes(data, 'ongoing')
            stamp = now()
            mutated, early = self._apply_ongoing_mutation(
                data, block, action, args, sources, stamp,
                approval_preview=approval_preview, approved_base=approved_base,
            )
            if early is not None:
                return early
            item, message = mutated
            if sources:
                item.update(sources=list(versions), citations=versions)
            after_bytes = self._section_bytes(data, 'ongoing')
            limit = self.section_budgets['ongoing']
            if after_bytes > limit and after_bytes > before_bytes:
                return _full_section('ongoing', before_bytes, after_bytes, limit, 'ongoing (complete or shorten an item)'), '被拒绝', 'ongoing'
            data['ongoing']['updated_at'] = stamp
            result = (message, '成功', 'ongoing')
            if key is not None:
                self._remember_idempotent(
                    data, key, fingerprint, result,
                    guard={'kind': 'ongoing_item', 'id': item['id'], 'status': item['status'], 'text': _norm_text(item['text'])},
                )
            self._commit_with_version(f'ongoing_{action}', before, data)
            seen['ongoing'] = stamp
            return self._ongoing_receipt(data, result)

    def _list_ongoing(self, args):
        status, offset = args.get('status') or 'completed', args.get('offset', 0)
        if status not in ('completed', 'active', 'uncertain', 'all'):
            return 'status must be completed, active, uncertain or all.', '被拒绝', 'ongoing'
        if type(offset) is not int or offset < 0:
            return 'offset must be a non-negative integer.', '被拒绝', 'ongoing'
        return format_ongoing_history(self.read()['ongoing']['items'], status, offset), '成功', 'ongoing'

    def profile_edit(self, args, *, approval_preview=False, approved_base=None):
        def refused(msg):
            return msg, '被拒绝', 'jot_about_lan'

        if not isinstance(args, dict):
            return refused('arguments must be an object.')
        section, ops = args.get('section'), args.get('ops')
        if section not in EDIT_SECTIONS:
            return refused('section must be facts, growth or relationship.')
        if not isinstance(ops, list) or not ops:
            return refused('ops must be a non-empty list of changes.')
        allow_protected = approved_base is not None
        with self.lock:
            try:
                data = self.read()
            except UserError as exc:
                return refused(str(exc))
            block = data[section]
            versions = (turn_provenance.get() or {}).get('profile_versions', {})
            if section in versions and block.get('updated_at', '') != versions[section]:
                return refused('Section changed since reading. Nothing was changed; read profile_sheet again.')
            if allow_protected and approved_base != json_fingerprint(block):
                return refused('The section changed after you read it. Nothing was changed; read profile_sheet again.')
            plan = self._plan_edit(data, args, allow_protected=allow_protected)
            if plan.get('error'):
                return refused(plan['error'])
            if 'diff' in plan:
                if approval_preview:
                    return {**plan, 'base': json_fingerprint(block)}
                return refused('User approval required.')
            sources = list(dict.fromkeys(ref for op in ops for ref in op.get('sources', [])))
            self._commit_with_version('profile_edit', data, plan['data'], sources=sources)
            versions[section] = plan['data'][section]['updated_at']
            return plan['message'], '成功', 'jot_about_lan'

    def _plan_edit(self, data, args, allow_protected):
        section, ops = args['section'], args['ops']
        for op in ops:
            if not isinstance(op, dict) or op.get('op') not in ('add', 'replace', 'retire'):
                return {'error': 'Each op needs op = add, replace or retire. Nothing was changed.'}
            if op['op'] != 'retire' and (not isinstance(op.get('text'), str) or not op['text'].strip()):
                return {'error': f"{op['op']} needs non-empty text. Nothing was changed."}
            if op['op'] != 'add' and not isinstance(op.get('id'), str):
                return {'error': f'Missing id for {section}. Nothing was changed.'}

            if 'sources' in op and (not isinstance(op['sources'], list) or not all(isinstance(r, str) and r.strip() for r in op['sources'])):
                return {'error': 'sources must be a list of non-empty strings. Nothing was changed.'}

        work = deepcopy(data)
        plan = self._plan_relationship(work, ops) if section == 'relationship' else self._plan_section(work, section, ops)
        if 'error' in plan:
            return plan
        before, after = self._section_bytes(data, section), self._section_bytes(work, section)
        limit = self.section_budgets[section]
        if after > limit and after > before:
            return {'error': _full_section(section, before, after, limit), 'code': 'rejected_budget'}
        freed = before - after
        change = f'freed {freed} UTF-8 bytes' if freed > 0 else (f'used {-freed} more UTF-8 bytes' if freed < 0 else 'no net byte change')
        if plan['protected'] and not allow_protected:
            return {
                'summary': f'{len(ops)} change(s) to {section}; {change}', 'diff': '\n'.join(plan['changes']),
            }
        work[section]['updated_at'] = now()
        parts = [f'Saved {len(ops)} change(s) in one save.',
                 f'{section}: {before} → {after} UTF-8 bytes ({change}); {max(0, limit - after)} of {limit} remain.']
        if plan['protected']:
            parts.append('The user approved this edit.')
        if section in SECTIONS:
            changed = {part for op in ops for part in _paragraphs(op.get('text'))}
            parts.extend(row['id'] for row in text_entries(section, work[section]) if row['text'] in changed)
            parts.extend('retired ' + op['id'] for op in ops if op['op'] == 'retire')
        parts.extend(note for note in plan.get('notes', ()) if note)
        return {'data': work, 'message': ' '.join(parts)}

    def _plan_section(self, work, section, ops):
        block = work[section]
        originals = {row['id']: row for row in text_entries(section, block)}
        citations = block.get('citations', {})
        try:
            versions = self._citation_versions({ref for op in ops for ref in op.get('sources', [])})
        except (UserError, OSError, ValueError) as exc:
            return {'error': str(exc)}
        edits, additions, changes = {}, [], []
        protected = False
        for op in ops:
            kind, key = op['op'], op.get('id')
            parts = [] if kind == 'retire' else _paragraphs(op['text'])
            for part in parts:
                if error := self._automatic_write_error(work, part):
                    return {'error': error, 'code': 'blocked_sovereignty'}
            inherited = op.get('inherit_from', [])
            if not isinstance(inherited, list) or any(not isinstance(k, str) or k not in originals for k in inherited):
                return {'error': 'Use current paragraph ids from profile_sheet. Nothing was changed.'}
            if kind != 'add':
                if key not in originals or key in edits:
                    return {'error': f'No current {section} paragraph available for id {key}. Nothing was changed; read profile_sheet again.'}
                row = originals[key]
                protected |= row['requires_approval'] and parts != [row['text']]
                if 'sources' not in op:
                    inherited = [key, *inherited]
            refs = {r: v for k in inherited for r, v in citations.get(k, {}).items()}
            refs.update({r: versions[r] for r in op.get('sources', [])})
            if kind == 'add':
                additions.extend((part, refs) for part in parts)
                changes.append('add: ' + op['text'])
            else:
                edits[key] = [(part, refs) for part in parts]
                changes.append(f"{kind} {key}: {row['text']}" + (' -> ' + op['text'] if parts else ''))

        remaining = Counter(block.get('lan_text') or ())
        paragraphs, owned = [], []
        for key, row in originals.items():
            text = row['text']
            values = edits.get(key, [(text, citations.get(key))])
            paragraphs.extend(values)
            if remaining[text]:
                owned.extend(part for part, _ in values)
                remaining[text] -= 1
        block['lan_text'] = owned
        set_paragraphs(block, section, paragraphs + additions)
        return {'protected': protected, 'changes': changes}

    def _plan_relationship(self, work, ops):
        block = work.get('relationship') or {}
        items = block.setdefault('items', [])
        current = {str(it.get('id')): it for it in items if isinstance(it, dict) and it.get('status') != 'outdated'}
        protected, notes, changes, superseding = False, [], [], []
        for op in ops:
            kind, key = op['op'], op.get('id')
            inherited = []
            if kind == 'add':
                text = op['text'].strip()
                if any(_norm_text(r.get('text')) == _norm_text(text) for r in current.values()):
                    return {'error': 'An identical current relationship note already exists. Nothing was changed.'}
            else:
                target = current.get(key)
                if target is None:
                    return {'error': f'No current relationship note with id {key}. Nothing was changed.'}
                if target.get('locked'):
                    return {'error': f'{key} is locked by {user_name(self.cfg)}. Nothing was changed.', 'code': 'blocked_sovereignty'}
                protected |= target.get('source') == 'user'
                if kind == 'retire':
                    changes.append(f'retire {key}: {target.get("text", "")}')
                    target.update(status='outdated', updated_at=now())
                    current.pop(key)
                    notes.append(f'Retired {key}.')
                    continue
                refs = op.get('inherit_from') or []
                if not isinstance(refs, list) or not all(isinstance(r, str) for r in refs):
                    return {'error': 'inherit_from must be a list of ids. Nothing was changed.'}
                for ref in dict.fromkeys([key, *refs]):
                    if ref not in current:
                        return {'error': f'No current relationship note with id {ref}. Nothing was changed.'}
                    inherited.append(current[ref])
                protected |= any(r.get('source') == 'user' for r in inherited)

            result = self._plan_relationship_item(work, op, inherited)
            if 'error' in result:
                return result
            item = result['item']
            items.append(item)
            current[item['id']] = item
            notes.append(f"{item['id']} ({item['status']}). " + result['note'])
            if kind == 'add':
                changes.append('add: ' + item['text'])
            else:
                changes.append(f'replace {key}: {target.get("text", "")} -> {item["text"]}')
                superseding.append((item['id'], inherited[1:]))
                target.update(status='outdated', updated_at=now(), superseded_by=item['id'])
                current.pop(key)
        for new_id, inherited in superseding:
            for row in inherited:
                if row.get('status') == 'outdated' and not row.get('superseded_by'):
                    row['superseded_by'] = new_id
        self._validate_items('relationship', items)
        return {'protected': protected, 'changes': changes, 'notes': notes}

    def _plan_relationship_item(self, work, op, inherited):
        text = op['text'].strip()
        explicit = op.get('sources', [])
        requested = op.get('status')
        user_owned = any(row['source'] == 'user' for row in inherited)
        if 'sources' in op or not inherited:
            proof = self._evaluate_sources(explicit, seen_versions=(turn_provenance.get() or {}).get('chat_versions'))
            sources, missing = proof['kept_refs'], proof['missing_refs']
            evidence_state = proof['evidence_state']
            supported = evidence_state in ('valid', 'partial_stale')
            confirmed = requested == 'confirmed' and supported
            note = 'Some references were unavailable.' if proof['dropped'] or missing or proof['source_unavailable'] else ''
            if not sources and not note:
                note = 'Unconfirmed personal understanding.'
        else:
            sources = sorted({ref for row in inherited for ref in row.get('sources', ())
                              if ref not in row.get('missing_refs', ())})
            supported = any(row['source'] == 'evidence' and row.get('evidence_state') not in ('invalid', 'none', 'unavailable')
                            and set(row.get('sources', ())).difference(row.get('missing_refs', ())) for row in inherited)
            confirmed = requested == 'confirmed' and supported and all(r['status'] == 'confirmed' for r in inherited)
            missing = sorted({ref for r in inherited for ref in r.get('missing_refs', ())})
            evidence_state = ('partial_stale' if missing else 'valid') if supported else ('invalid' if missing else 'none')
            note = f'Carried {len(sources)} source reference(s).'

        source = 'user' if user_owned else 'evidence' if supported else 'character'
        if source != 'user':
            previous = inherited[0] if inherited else None
            if error := self._automatic_write_error(work, text, source=source, previous=previous):
                return {'error': error, 'code': 'blocked_sovereignty'}
        stamp = now()
        item = {'id': uuid.uuid4().hex[:12], 'text': text, 'status': 'confirmed' if confirmed else 'uncertain',
                'source': source, 'sources': sources, 'authored_by': 'character', 'created_at': stamp, 'updated_at': stamp}
        if evidence_state and evidence_state != 'none':
            item['evidence_state'] = evidence_state
        if missing:
            item['missing_refs'] = list(missing)
            item['stale_ref'] = True
        return {'item': item, 'note': note}

    def _ongoing_receipt(self, data, result):
        remaining = max(0, self.section_budgets['ongoing'] - self._section_bytes(data, 'ongoing'))
        message = re.sub(r' ongoing(?: is now \d+ of \d+ bytes;|: \d+ of \d+ bytes used\.)', '', result[0])
        return f'{message} {remaining} UTF-8 bytes remain in ongoing.', result[1], 'ongoing'


def cognition_budget_for(learned_status):
    """Project the admission budget into the Brain/diagnostics response."""
    sections = (learned_status.get('budgets') or {}).get('sections')
    if not sections:
        return {'used_bytes': 0, 'max_bytes': int(learned_status.get('max_bytes') or 4000),
                'by_section': dict.fromkeys(ALL_SECTIONS, 0)}
    return {
        'used_bytes': sum(r['used_bytes'] for r in sections.values()),
        'max_bytes': sum(r['max_bytes'] for r in sections.values()),
        'by_section': {k: r['used_bytes'] for k, r in sections.items()},
        'sections': sections,
    }
