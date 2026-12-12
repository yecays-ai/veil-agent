"""On-demand profile maintenance: a full editable manifest and one atomic multi-entry save.

Peter reads the manifest when he decides to tidy; it is never injected into every request.
The manifest reports facts, permissions, provenance and capacity, never a "mergeable" score.
"""
from collections import Counter
import hashlib
import json
import re
import uuid

from veil.brain.learned_evidence import ALL_SECTIONS, SECTIONS, SOURCE_RANK, _norm_text
from veil.core.agent_types import UserError, identity_text, now

EDIT_SECTIONS = ('facts', 'growth', 'relationship')


def _paragraphs(text):
    return [part.strip() for part in re.split(r'\n[ \t]*\n', str(text or '')) if part.strip()]


def _sha(text):
    return hashlib.sha256(str(text).encode('utf-8')).hexdigest()[:10]


def _bytes(value):
    return len(str(value or '').encode('utf-8'))


def _full_section(section, before_bytes, after_bytes, limit, tool='profile_edit'):
    return (f'{section} is full: {before_bytes} of {limit} UTF-8 bytes used; this write would reach {after_bytes}. '
            f'Nothing was changed. The {section} limit is {limit} UTF-8 bytes; merge, shorten or retire existing text with {tool} first. Other sections are unaffected.')


def _change_text(before, after):
    freed = before - after
    if freed > 0:
        text = f'freed {freed} UTF-8 bytes'
    elif freed < 0:
        text = f'used {-freed} more UTF-8 bytes'
    else:
        text = 'no net byte change'
    return freed, text


def _fingerprint(data, section):
    if section == 'relationship':
        rows = []
        for item in (data.get('relationship') or {}).get('items') or []:
            if not isinstance(item, dict):
                continue
            rows.append([item.get(key) for key in (
                'id', 'text', 'status', 'source', 'sources', 'locked', 'superseded_by',
                'evidence_state', 'stale_ref', 'missing_refs')])
        return hashlib.sha256(json.dumps(
            sorted(rows, key=lambda row: str(row[0])), ensure_ascii=False).encode('utf-8')).hexdigest()
    if section == 'ongoing':
        rows = []
        for item in (data.get('ongoing') or {}).get('items') or []:
            if not isinstance(item, dict):
                continue
            rows.append([item.get(key) for key in (
                'id', 'text', 'status', 'sources', 'lan_text', 'lan_completed',
                'completed_at', 'updated_at')])
        return hashlib.sha256(json.dumps(
            sorted(rows, key=lambda row: str(row[0])), ensure_ascii=False).encode('utf-8')).hexdigest()
    block = data.get(section) or {}
    return hashlib.sha256(json.dumps(
        [block.get('text', ''), block.get('lan_text') or []], ensure_ascii=False).encode('utf-8')).hexdigest()


def preserved_lan_text(old_text, new_text, old_lan):
    """Paragraphs Lan wrote keep their authorship when she saves a whole section.

    Unchanged paragraphs of Peter's stay his; only paragraphs that are new or changed by Lan
    become hers. One desktop save therefore no longer freezes the whole section.
    """
    remaining = Counter(_paragraphs(old_text))
    mine = Counter(part for part in (old_lan or []) if isinstance(part, str))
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


def text_entries(section, block):
    lan = Counter(part for part in (block.get('lan_text') or []) if isinstance(part, str))
    paragraphs = _paragraphs(block.get('text'))
    totals = Counter(paragraphs)
    rows = []
    for index, text in enumerate(paragraphs, 1):
        author = 'character' if not lan[text] else 'user' if lan[text] >= totals[text] else 'unknown'
        rows.append({
            'id': f'{section}:{index}:{_sha(text)}',
            'text': text,
            'author': author,
            'locked': False,
            'status': 'current',
            'sources': [],
            'bytes': _bytes(text),
            'editable': True,
            'requires_approval': bool(lan[text]),
            'reason': ('identical paragraphs have mixed authorship; needs approval'
                       if author == 'unknown' else 'written by Lan; needs her approval' if lan[text] else ''),
        })
    return rows


def relationship_entries(items):
    rows = []
    for item in items or []:
        if not isinstance(item, dict) or item.get('status') == 'outdated':
            continue
        source = str(item.get('source') or 'character')
        locked = bool(item.get('locked'))
        rows.append({
            'id': str(item.get('id') or ''),
            'text': str(item.get('text') or ''),
            'author': str(item.get('authored_by') or ('user' if source == 'user' else 'character')),
            'source': source,
            'locked': locked,
            'status': str(item.get('status') or ''),
            'sources': list(item.get('sources') or []),
            'bytes': _bytes(item.get('text')),
            'editable': not locked,
            'requires_approval': source == 'user' and not locked,
            'reason': ('locked by Lan' if locked else
                       'written by Lan; needs her approval' if source == 'user' else ''),
        })
    return rows


def ongoing_entries(items):
    rows = []
    for item in items or []:
        if not isinstance(item, dict) or item.get('status') not in ('active', 'uncertain'):
            continue
        lan = bool(item.get('lan_text') or item.get('lan_completed'))
        rows.append({
            'id': str(item.get('id') or ''),
            'text': str(item.get('text') or ''),
            'author': 'user' if item.get('lan_text') else 'character',
            'locked': False,
            'status': str(item.get('status') or ''),
            'sources': list(item.get('sources') or []),
            'bytes': _bytes(item.get('text')),
            'editable': True,
            'requires_approval': lan,
            'reason': 'written by Lan; needs her approval' if lan else '',
        })
    return rows


def manifest_entries(data, section):
    block = data.get(section) or {}
    if section in ('facts', 'growth'):
        return text_entries(section, block)
    if section == 'relationship':
        return relationship_entries(block.get('items') or [])
    return ongoing_entries(block.get('items') or [])


def format_ongoing_history(items, status, offset=0):
    rows = [item for item in items if status == 'all' or item['status'] == status]
    if not rows:
        return f'No {status} ongoing items.'
    if offset >= len(rows):
        return f'No {status} ongoing items at offset {offset}.'
    lines, used = [], 0
    for item in rows[offset:]:
        stamp = ''
        when = item.get('completed_at', '')
        if item['status'] == 'completed' and isinstance(when, str) and when:
            stamp = ' (completed ' + when[:16].replace('T', ' ') + ')'
        marks = [text for text, flag in (('written by Lan', item.get('lan_text')),
                                         ('completed by Lan', item.get('lan_completed'))) if flag]
        note = ' [' + '; '.join(marks) + ']' if marks else ''
        line = f'- {item["id"]}{stamp}: {item["text"].strip()}{note}'
        size = _bytes(line) + 1
        if lines and used + size > 3000:
            break
        lines.append(line)
        used += size
    end = offset + len(lines)
    header = f'{len(rows)} {status} ongoing item(s); showing {offset + 1}–{end}.'
    if end < len(rows):
        header += f' Call ongoing_update with action=list, status={status}, offset={end} to continue.'
    return '\n'.join([header, *lines])


class ProfileMaintenance:
    def _section_bytes(self, data, section):
        if section in SECTIONS:
            return _bytes((data.get(section) or {}).get('text', ''))
        if section == 'ongoing':
            items = (data.get('ongoing') or {}).get('items') or []
            return sum(_bytes(item.get('text', '')) for item in items
                       if isinstance(item, dict) and item.get('status') in ('active', 'uncertain'))
        if section == 'relationship':
            items = (data.get('relationship') or {}).get('items') or []
            return sum(_bytes(item.get('text', '')) for item in items
                       if isinstance(item, dict) and item.get('status') in ('confirmed', 'uncertain'))
        return 0

    def section_budget_status(self, data=None):
        if data is None:
            data = self._load()
        sections = {}
        degraded = []
        total_used = 0
        for sec in ALL_SECTIONS:
            used = self._section_bytes(data, sec)
            limit = self.section_budgets[sec]
            over = max(0, used - limit)
            is_over = over > 0
            if is_over:
                degraded.append(sec)
            total_used += used
            sections[sec] = {
                'used_bytes': used,
                'max_bytes': limit,
                'remaining_bytes': max(0, limit - used),
                'over_bytes': over,
                'degraded': is_over,
            }
        return {
            'sections': sections,
            'used_bytes': total_used,
            'max_bytes': self.max_bytes,
            'degraded_sections': degraded,
            'capacity_degraded': bool(degraded),
        }

    def _check_section_budget(self, data, section, before_bytes=None):
        after = self._section_bytes(data, section)
        limit = self.section_budgets[section]
        if after <= limit:
            return
        if before_bytes is not None and after <= before_bytes:
            return
        over = after - limit
        raise UserError(
            f'{section} 分区超出独立上限 {over} 字节（当前 {after} / {limit} B）；没有保存。'
            f'请精简 {section} 分区至少 {over} 字节，其他分区不受影响。'
        )

    def rewrite_dream_section(self, section, old_text, new_text, *,
                              status='uncertain', sources=(), idempotency_key=None):
        # Only rewrite the complete section Dream actually read.
        name = 'profile_replace'  # Keep the existing ledger identity for restart replay.
        if section not in ('facts', 'growth') or not isinstance(old_text, str) or not isinstance(new_text, str):
            return 'Dream rewrite needs facts or growth and complete text.', '被拒绝', name
        args = {'section': section, 'old_text': old_text, 'new_text': new_text,
                'status': status, 'sources': list(sources), 'full_section': True}
        if idempotency_key is not None:
            args['idempotency_key'] = idempotency_key
        with self.lock:
            try:
                data = self._load()
                key, fingerprint = self._operation_identity(name, args)
                replayed = self._idempotent_result(data, key, fingerprint)
            except UserError as exc:
                return str(exc), '被拒绝', name
            if replayed is not None:
                return self._capacity_receipt(data, section, replayed)
            before = data[section]['text']
            if before != old_text:
                return 'Section changed since the request; nothing was changed.', '被拒绝', name
            after = re.sub(r'\n{3,}', '\n\n', new_text).strip()
            old_parts, new_parts = set(_paragraphs(before)), set(_paragraphs(after))
            if any(part in old_parts and part not in new_parts for part in data[section].get('lan_text', [])):
                return identity_text('Cannot replace text saved by {user_name}.', self.cfg), '被拒绝', name
            candidate = '\n\n'.join(sorted(new_parts - old_parts))
            return self._save_profile_text(data, section, name, self._section_bytes(data, section),
                                           after, candidate, key, fingerprint, sources)

    def _save_profile_text(self, data, section, name, before_bytes, after, candidate, key, fingerprint, sources):
        error = self._automatic_write_error(data, candidate)
        if error:
            return error, '被拒绝', name
        old_data = json.loads(json.dumps(data, ensure_ascii=False))
        data[section]['text'] = after
        data[section]['updated_at'] = now()
        after_bytes = self._section_bytes(data, section)
        limit = self.section_budgets[section]
        if after_bytes > limit and after_bytes > before_bytes:
            return _full_section(section, before_bytes, after_bytes, limit), '被拒绝', name
        result = ('Saved. It takes effect from the next request.', '成功', name)
        guard = {'kind': 'section_text', 'section': section, 'text': _norm_text(after)}
        if key is not None:
            self._remember_idempotent(data, key, fingerprint, result, guard=guard)
        self._commit_with_version(name, old_data, data, sources=sources)
        return self._capacity_receipt(data, section, result)

    # ---------------------------------------------------------------- read

    def profile_manifest(self, args=None):
        args = args if isinstance(args, dict) else {}
        section = args.get('section')
        if section is not None and section not in ALL_SECTIONS:
            return 'section must be facts, growth, relationship or ongoing.', '被拒绝', 'profile_manifest'
        try:
            data = self._load()
        except UserError as exc:
            return str(exc), '被拒绝', 'profile_manifest'
        sections = {}
        for name in ([section] if section else ALL_SECTIONS):
            block = data.get(name) or {}
            limit = self.section_budgets[name]
            used = self._section_bytes(data, name)
            entries = manifest_entries(data, name)
            sections[name] = {
                'used_bytes': used,
                'max_bytes': limit,
                'remaining_bytes': max(0, limit - used),
                'updated_at': block.get('updated_at', ''),
                'entries': entries,
            }
            if not any(row['editable'] for row in entries):
                sections[name]['note'] = 'No entry here can be changed by you right now; there is nothing to merge or shorten.'
        return json.dumps({'sections': sections}, ensure_ascii=False), '成功', 'profile_manifest'

    # ---------------------------------------------------------------- write

    def profile_edit(self, args, allow_protected=False):
        preview = self.preview_edit(args)
        if not preview.get('ok'):
            return preview.get('message', 'Nothing was changed.'), '被拒绝', 'profile_edit'
        return self.apply_edit(args, preview['base'], allow_protected=allow_protected)

    def preview_edit(self, args):
        if not isinstance(args, dict):
            return {'ok': False, 'message': 'arguments must be an object.'}
        section = args.get('section')
        if section not in EDIT_SECTIONS:
            return {'ok': False, 'message': 'section must be facts, growth or relationship.'}
        ops = args.get('ops')
        if not isinstance(ops, list) or not 1 <= len(ops) <= 20:
            return {'ok': False, 'message': 'ops must be a list of 1 to 20 changes.'}
        try:
            data = self._load()
        except UserError as exc:
            return {'ok': False, 'message': str(exc)}
        plan = self._plan_edit(data, args, allow_protected=False)
        if plan.get('error'):
            return {'ok': False, 'message': plan['error']}
        block = data.get(section) or {}
        return {
            'ok': True,
            'base': {'section': section, 'updated_at': block.get('updated_at', ''),
                     'fingerprint': _fingerprint(data, section)},
            'needs_approval': plan['needs_approval'],
            'protected': plan['protected'],
            'summary': plan['summary'],
            'diff': plan['diff'],
            'approval_prompt': plan['approval_prompt'],
            'approval_message': plan['approval_message'],
        }

    def preview_ongoing(self, args):
        action = args.get('action') if isinstance(args, dict) else None
        item_id = args.get('id') if isinstance(args, dict) else None
        if action not in ('update', 'complete', 'reopen') or not isinstance(item_id, str):
            return {'ok': True, 'needs_approval': False, 'base': {}, 'summary': '', 'diff': ''}
        try:
            data = self._load()
        except UserError as exc:
            return {'ok': False, 'message': str(exc)}
        block = data.get('ongoing') or {}
        item = next((row for row in block.get('items') or []
                     if isinstance(row, dict) and row.get('id') == item_id), None)
        base = {'section': 'ongoing', 'updated_at': block.get('updated_at', ''),
                'fingerprint': _fingerprint(data, 'ongoing')}
        if item is None:
            return {'ok': True, 'needs_approval': False, 'base': base, 'summary': '', 'diff': ''}
        changes, protected = [], []
        if action == 'update':
            text = args.get('text')
            if isinstance(text, str) and text.strip() and text.strip() != item.get('text'):
                changes.append(f"update {item_id}: {item.get('text', '')} -> {text.strip()}")
                if item.get('lan_text'):
                    protected.append(str(item.get('text') or ''))
            status = args.get('status')
            if status in ('active', 'uncertain') and item.get('lan_completed'):
                protected.append(str(item.get('text') or ''))
                changes.append(f"reopen {item_id}: {item.get('text', '')}")
        elif action == 'reopen' and item.get('lan_completed'):
            protected.append(str(item.get('text') or ''))
            changes.append(f"reopen {item_id}: {item.get('text', '')}")
        protected = list(dict.fromkeys(part for part in protected if part))
        return {
            'ok': True,
            'base': base,
            'needs_approval': bool(protected),
            'protected': protected,
            'summary': f"{action} {item_id}",
            'diff': '\n'.join(changes),
            'approval_prompt': identity_text(
                '{character_name} wants to change text {user_name} wrote in ', self.cfg) + 'ongoing:',
            'approval_message': ('Nothing changed. This would change text written by '
                                 + self._user_name() + '. She has to approve it first.'),
        }

    def apply_edit(self, args, base, allow_protected=False):
        if not isinstance(args, dict) or not isinstance(base, dict):
            return 'arguments must be an object.', '被拒绝', 'profile_edit'
        section = args.get('section')
        if section not in EDIT_SECTIONS or base.get('section') != section:
            return 'section must be facts, growth or relationship.', '被拒绝', 'profile_edit'
        with self.lock:
            try:
                data = self._load()
            except UserError as exc:
                return str(exc), '被拒绝', 'profile_edit'
            block = data.get(section) or {}
            if (block.get('updated_at', '') != base.get('updated_at')
                    or _fingerprint(data, section) != base.get('fingerprint')):
                return ('The section changed after you read it. Nothing was changed; '
                        'read profile_manifest again and retry.'), '被拒绝', 'profile_edit'
            plan = self._plan_edit(data, args, allow_protected=allow_protected)
            if plan.get('error'):
                return plan['error'], '被拒绝', 'profile_edit'
            if plan['needs_approval']:
                return plan['approval_message'], '被拒绝', 'profile_edit'
            before = json.loads(json.dumps(data, ensure_ascii=False))
            result = self._edit_receipt(plan, allow_protected)
            sources = ()
            if section == 'facts':
                refs = [ref for op in args['ops'] for ref in (op.get('sources') or [])
                        if isinstance(ref, str) and ref.startswith('chat:')]
                if refs:
                    sources = [row['id'] for row in self._evaluate_sources(refs)['raw_origins']]
                    if set(refs) - set(sources):
                        return 'Use a chat reference from a real user message. Nothing was changed.', '被拒绝', 'profile_edit'
            self._commit_with_version('profile_edit', before, plan['data'], sources=sources)
            return result

    # ---------------------------------------------------------------- planning

    def _plan_edit(self, data, args, allow_protected):
        section = args.get('section')
        ops = args.get('ops')
        work = json.loads(json.dumps(data, ensure_ascii=False))
        if section == 'relationship':
            return self._plan_relationship(work, ops, allow_protected)
        return self._plan_section(work, section, ops, allow_protected)

    def _plan_section(self, work, section, ops, allow_protected):
        block = work.get(section) or {}
        before = self._section_bytes(work, section)
        limit = self.section_budgets[section]
        originals = [{'text': text, 'lan': False} for text in _paragraphs(block.get('text'))]
        present = {entry['text'] for entry in originals}
        before_lan = [part for part in (block.get('lan_text') or [])
                      if isinstance(part, str) and part in present]
        remaining_lan = Counter(before_lan)
        for entry in originals:
            entry['lan'] = bool(remaining_lan[entry['text']])
        removed, replaced, additions, changes, protected = set(), {}, [], [], []
        for op in ops:
            if not isinstance(op, dict) or op.get('op') not in ('add', 'replace', 'retire'):
                return {'error': 'Each op needs op = add, replace or retire. Nothing was changed.'}
            kind = op['op']
            if kind == 'add':
                text = op.get('text')
                if not isinstance(text, str) or not _paragraphs(text):
                    return {'error': 'add needs non-empty text. Nothing was changed.'}
                for part in _paragraphs(text):
                    error = self._automatic_write_error(work, part)
                    if error:
                        return {'error': error + ' Nothing was changed.'}
                additions.extend({'text': part, 'lan': False} for part in _paragraphs(text))
                changes.append('add: ' + text)
                continue
            index, error = self._locate_section(section, op.get('id'), originals)
            if error:
                return {'error': error}
            if index in removed or index in replaced:
                return {'error': f'Entry {op.get("id")} is targeted twice. Nothing was changed.'}
            target = originals[index]
            if kind == 'replace':
                text = op.get('text')
                if not isinstance(text, str) or not _paragraphs(text):
                    return {'error': 'replace needs non-empty text. Nothing was changed.'}
                for part in _paragraphs(text):
                    error = self._automatic_write_error(work, part)
                    if error:
                        return {'error': error + ' Nothing was changed.'}
                if target['lan'] and _paragraphs(text) != [target['text']]:
                    protected.append(target['text'])
                replaced[index] = [{'text': part, 'lan': target['lan']}
                                   for part in _paragraphs(text)]
                changes.append(f'replace {op["id"]}: {target["text"]} -> {text}')
            else:
                if target['lan']:
                    protected.append(target['text'])
                removed.add(index)
                changes.append(f'retire {op["id"]}: {target["text"]}')
        entries = []
        for index, original in enumerate(originals):
            if index in removed:
                continue
            if index in replaced:
                entries.extend(replaced[index])
            else:
                part = original['text']
                entries.append({'text': part, 'lan': bool(remaining_lan[part])})
                if remaining_lan[part]:
                    remaining_lan[part] -= 1
        entries.extend(additions)
        after_text = '\n\n'.join(entry['text'] for entry in entries)
        after_lan = [entry['text'] for entry in entries if entry['lan']]
        after = _bytes(after_text)
        if after > limit and after > before:
            return {'error': self._budget_error(section, before, after, limit)}
        work[section]['text'] = after_text
        work[section]['lan_text'] = after_lan
        work[section]['updated_at'] = now()
        return self._plan_result(work, section, ops, before, after, limit, list(dict.fromkeys(protected)),
                                 allow_protected, changes=changes)

    def _plan_relationship(self, work, ops, allow_protected):
        block = work.get('relationship') or {}
        items = block.setdefault('items', [])
        current = {str(item.get('id')): item for item in items
                   if isinstance(item, dict) and item.get('status') != 'outdated'}
        before = self._section_bytes(work, 'relationship')
        limit = self.section_budgets['relationship']
        protected = []
        notes = []
        changes = []
        superseding = []
        for op in ops:
            if not isinstance(op, dict) or op.get('op') not in ('add', 'replace', 'retire'):
                return {'error': 'Each op needs op = add, replace or retire. Nothing was changed.'}
            kind = op['op']
            if kind == 'add':
                text = op.get('text')
                if not isinstance(text, str) or not text.strip():
                    return {'error': 'add needs non-empty text. Nothing was changed.'}
                text = text.strip()
                if any(_norm_text(row.get('text')) == _norm_text(text) for row in current.values()):
                    return {'error': 'An identical current relationship note already exists. Nothing was changed.'}
                status = op.get('status') if op.get('status') in ('confirmed', 'uncertain') else 'uncertain'
                sources = op.get('sources') if isinstance(op.get('sources'), list) else []
                if not all(isinstance(ref, str) for ref in sources):
                    return {'error': 'sources must be a list of strings. Nothing was changed.'}
                provenance = self._relationship_provenance(status, sources, claim_text=text, data=work)
                error = self._automatic_write_error(work, text, source=provenance['source'])
                if error:
                    return {'error': error + ' Nothing was changed.'}
                item = self._new_relationship_item(text, provenance, notes)
                items.append(item)
                current[item['id']] = item
                changes.append('add: ' + text)
                continue
            item_id = op.get('id')
            target = current.get(item_id)
            if target is None:
                return {'error': f'No current relationship note with id {item_id}. Nothing was changed.'}
            if target.get('locked'):
                return {'error': f'{item_id} is locked by {self._user_name()}. Nothing was changed.'}
            if kind == 'retire':
                if target.get('source') == 'user':
                    protected.append(target.get('text', ''))
                changes.append(f'retire {item_id}: {target.get("text", "")}')
                target['status'] = 'outdated'
                target['updated_at'] = now()
                current.pop(item_id, None)
                notes.append(f'Retired {item_id}.')
                continue
            text = op.get('text')
            if not isinstance(text, str) or not text.strip():
                return {'error': 'replace needs non-empty text. Nothing was changed.'}
            text = text.strip()
            inherit_ids = op.get('inherit_from') or []
            if not isinstance(inherit_ids, list) or not all(isinstance(ref, str) for ref in inherit_ids):
                return {'error': 'inherit_from must be a list of ids. Nothing was changed.'}
            inherited = [target]
            for ref in dict.fromkeys(inherit_ids):
                if ref == item_id:
                    continue
                row = current.get(ref)
                if row is None:
                    return {'error': f'No current relationship note with id {ref}. Nothing was changed.'}
                inherited.append(row)
            if any(row.get('source') == 'user' for row in inherited):
                protected.extend(row.get('text', '') for row in inherited if row.get('source') == 'user')
            replacement, note = self._replacement(target, inherited, text, op, work)
            if replacement.get('error'):
                return {'error': replacement['error'] + ' Nothing was changed.'}
            items.append(replacement['item'])
            current[replacement['item']['id']] = replacement['item']
            changes.append(f'replace {item_id}: {target.get("text", "")} -> {text}')
            superseding.append((replacement['item']['id'], [ref for ref in inherit_ids if ref != item_id]))
            target['status'] = 'outdated'
            target['updated_at'] = now()
            target['superseded_by'] = replacement['item']['id']
            current.pop(item_id, None)
            notes.append(note)
        for new_id, refs in superseding:
            for ref in refs:
                row = next((item for item in items if isinstance(item, dict) and item.get('id') == ref), None)
                if row is not None and row.get('status') == 'outdated' and not row.get('superseded_by'):
                    row['superseded_by'] = new_id
        self._validate_relationship_items(items)
        after = self._section_bytes(work, 'relationship')
        if after > limit and after > before:
            return {'error': self._budget_error('relationship', before, after, limit)}
        block['updated_at'] = now()
        return self._plan_result(work, 'relationship', ops, before, after, limit,
                                 list(dict.fromkeys(protected)), allow_protected, notes,
                                 changes=changes)

    def _replacement(self, target, inherited, text, op, work):
        inherited_sources = sorted({str(ref) for row in inherited for ref in (row.get('sources') or [])})
        explicit = op.get('sources') if isinstance(op.get('sources'), list) and op.get('sources') else None
        requested = op.get('status') if op.get('status') in ('confirmed', 'uncertain') else None
        notes = []
        if explicit:
            if not all(isinstance(ref, str) for ref in explicit):
                return {'error': 'sources must be a list of strings.'}
            provenance = self._relationship_provenance(requested or 'uncertain', explicit,
                                                       claim_text=text, data=work)
            sources = sorted(set(provenance['sources']) | set(inherited_sources))
            source = self._best_source([provenance['source']] + [row.get('source') for row in inherited])
            status = ('confirmed' if requested == 'confirmed' and provenance['status'] == 'confirmed'
                      and all(row.get('status') == 'confirmed' for row in inherited) else 'uncertain')
            evidence_state = provenance.get('evidence_state')
            missing_refs = provenance.get('missing_refs') or []
            notes.append('Checked the new evidence reference.')
        else:
            source = self._best_source([row.get('source') for row in inherited])
            status = ('confirmed' if requested == 'confirmed' and inherited_sources
                      and all(row.get('status') == 'confirmed' for row in inherited) else 'uncertain')
            sources = inherited_sources
            evidence_state = ('valid' if all(row.get('evidence_state') in (None, 'valid', 'none')
                                             for row in inherited) else 'partial_stale')
            missing_refs = sorted({ref for row in inherited for ref in (row.get('missing_refs') or [])})
            if inherited_sources:
                notes.append(f'Carried {len(inherited_sources)} source reference(s) from the notes being organized.')
        if source != 'user':
            error = self._automatic_write_error(work, text, source=source, previous=target)
            if error:
                return {'error': error}
        item = {
            'id': uuid.uuid4().hex[:12], 'text': text, 'status': status, 'source': source,
            'sources': sources, 'authored_by': 'character', 'created_at': now(), 'updated_at': now(),
        }
        if evidence_state and evidence_state != 'none':
            item['evidence_state'] = evidence_state
        if missing_refs:
            item['missing_refs'] = missing_refs
            item['stale_ref'] = True
        if any(row.get('stale_ref') for row in inherited):
            item['stale_ref'] = True
        return {'item': item}, ' '.join(notes) or f'Replaced {target.get("id")}.'

    def _new_relationship_item(self, text, provenance, notes):
        item = {
            'id': uuid.uuid4().hex[:12], 'text': text, 'status': provenance['status'],
            'source': provenance['source'], 'sources': provenance['sources'],
            'authored_by': 'character', 'created_at': now(), 'updated_at': now(),
        }
        if provenance.get('missing_refs'):
            item['missing_refs'] = provenance['missing_refs']
            item['stale_ref'] = True
        if provenance.get('evidence_state') not in (None, 'none'):
            item['evidence_state'] = provenance['evidence_state']
        if provenance.get('status') == 'uncertain' and not provenance.get('sources'):
            notes.append('The new note is uncertain because no evidence was supplied.')
        return item

    @staticmethod
    def _best_source(values):
        best = 'character'
        for value in values:
            if SOURCE_RANK.get(value, 0) > SOURCE_RANK.get(best, 0):
                best = value
        return best

    def _plan_result(self, work, section, ops, before, after, limit, protected, allow_protected,
                     notes=(), changes=()):
        protected = list(dict.fromkeys(part for part in protected if part))
        needs = bool(protected) and not allow_protected
        freed, change = _change_text(before, after)
        summary = f'{len(ops)} change(s) to {section}; {change}'
        lines = list(changes) if changes else [f'- {part[:140]}' for part in protected[:5]]
        diff = '\n'.join(lines)
        prompt = identity_text(
            '{character_name} wants to change text {user_name} wrote in ', self.cfg) + section + ':'
        return {
            'data': work, 'section': section, 'before_bytes': before, 'after_bytes': after,
            'limit': limit, 'freed': freed, 'protected': protected, 'needs_approval': needs,
            'allow_protected': allow_protected, 'summary': summary, 'diff': diff,
            'approval_message': (
                'Nothing changed. This would replace text written by ' + self._user_name()
                + '. She has to approve it first.' if needs else ''),
            'approval_prompt': prompt, 'notes': list(notes), 'ops_count': len(ops),
        }

    def _edit_receipt(self, plan, allow_protected):
        section = plan['section']
        _, change = _change_text(plan['before_bytes'], plan['after_bytes'])
        remaining = max(0, plan['limit'] - plan['after_bytes'])
        parts = [
            f"Saved {plan['ops_count']} change(s) in one save.",
            f"{section}: {plan['before_bytes']} → {plan['after_bytes']} UTF-8 bytes ({change}); "
            f"{remaining} of {plan['limit']} remain.",
        ]
        if allow_protected and plan['protected']:
            parts.append('The user approved replacing her text.')
        parts.extend(note for note in plan['notes'] if note)
        return ' '.join(parts), '成功', 'profile_edit'

    def _locate_section(self, section, entry_id, entries):
        if not isinstance(entry_id, str):
            return None, f'Missing id for {section}. Nothing was changed.'
        try:
            prefix, index_text, digest = entry_id.rsplit(':', 2)
            index = int(index_text) - 1
        except (ValueError, AttributeError):
            return None, f'Unknown {section} id {entry_id}. Nothing was changed.'
        if prefix != section or not 0 <= index < len(entries):
            return None, f'No current {section} paragraph with id {entry_id}. Nothing was changed.'
        if _sha(entries[index]['text']) != digest:
            return None, (f'{section} changed where {entry_id} points. Nothing was changed; '
                          'read profile_manifest again.')
        return index, ''

    def _budget_error(self, section, before, after, limit):
        return (f'{section} is full: {before} of {limit} UTF-8 bytes used; this batch would reach '
                f'{after}. Nothing was changed. Shorten or retire more entries in the same '
                f'profile_edit call; profile_manifest lists their ids.')

    def _user_name(self):
        from veil.core.agent_types import user_name
        return user_name(self.cfg)

    # ---------------------------------------------------------------- legacy receipt

    def _capacity_receipt(self, data, section, result):
        from veil.brain.learned_context import TIGHT_REMAINING_BYTES
        used, limit = self._section_bytes(data, section), self.section_budgets[section]
        left = max(0, limit - used)
        tool = 'ongoing_update' if section == 'ongoing' else 'profile_manifest'
        hint = (f' Only {left} UTF-8 bytes remain in {section}; use {tool} to see what can be '
                f'shortened or retired before writing more.') if left <= TIGHT_REMAINING_BYTES else ''
        message = re.sub(rf' {section}(?: is now \d+ of \d+ bytes;|: \d+ of \d+ bytes used\.)', '', result[0])
        return (f'{message} {section}: {used} of {limit} UTF-8 bytes used.' + hint, *result[1:])
