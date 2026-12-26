"""On-demand profile maintenance: a full editable manifest and one atomic multi-entry save.

Peter reads the manifest when he decides to tidy; it is never injected into every request.
The manifest reports facts, permissions, provenance and capacity, never a "mergeable" score.
"""
from collections import Counter
from copy import deepcopy
import hashlib
import json
import re
import uuid

from veil.brain.learned_evidence import ALL_SECTIONS, SECTIONS, SOURCE_RANK, _lift_exact_veto, _norm_text, _veto_text
from veil.core.agent_types import UserError, identity_text, now, user_name

EDIT_SECTIONS = ('facts', 'growth', 'relationship')
TIGHT_REMAINING_BYTES = 300
_FP_FIELDS = {
    'relationship': ('id', 'text', 'status', 'source', 'sources', 'locked', 'superseded_by',
                     'evidence_state', 'stale_ref', 'missing_refs'),
    'ongoing': ('id', 'text', 'status', 'sources', 'lan_text', 'lan_completed', 'completed_at', 'updated_at'),
}
_ITEM_LIVE_STATUSES = {'ongoing': ('active', 'uncertain'), 'relationship': ('confirmed', 'uncertain')}


def _paragraphs(text):
    return [part.strip() for part in re.split(r'\n[ \t]*\n', str(text or '')) if part.strip()]


def _sha(text):
    return hashlib.sha256(str(text).encode('utf-8')).hexdigest()[:10]


def _bytes(value):
    return len(str(value or '').encode('utf-8'))


def _full_section(section, before_bytes, after_bytes, limit, tool='jot_about_lan'):
    return (f'{section} is full: {before_bytes} of {limit} UTF-8 bytes used; this write would reach {after_bytes}. '
            f'Nothing was changed. The {section} limit is {limit} UTF-8 bytes; merge, shorten or retire existing text with {tool} first. Other sections are unaffected.')


def _change_text(before, after):
    freed = before - after
    text = f'freed {freed} UTF-8 bytes' if freed > 0 else (f'used {-freed} more UTF-8 bytes' if freed < 0 else 'no net byte change')
    return freed, text


def _fingerprint(data, section):
    block = data.get(section) or {}
    if section in _FP_FIELDS:
        fields = _FP_FIELDS[section]
        payload = sorted([[it.get(k) for k in fields] for it in (block.get('items') or []) if isinstance(it, dict)],
                         key=lambda r: str(r[0]))
    else:
        payload = [block.get('text', ''), block.get('lan_text') or []]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode('utf-8')).hexdigest()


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


def _entry(eid, text, author, *, status, sources=(), locked=False, editable=True, requires_approval=False, reason='', **extra):
    return {'id': eid, 'text': text, 'author': author, 'locked': locked, 'status': status,
            'sources': list(sources), 'bytes': _bytes(text), 'editable': editable,
            'requires_approval': requires_approval, 'reason': reason, **extra}


def text_entries(section, block):
    paragraphs = _paragraphs(block.get('text'))
    totals = Counter(paragraphs)
    lan = _owned_paragraphs(block.get('lan_text'), totals)
    rows = []
    for index, text in enumerate(paragraphs, 1):
        author = 'character' if not lan[text] else 'user' if lan[text] >= totals[text] else 'unknown'
        reason = ('identical paragraphs have mixed authorship; needs approval' if author == 'unknown'
                  else 'written by the user; needs their approval' if lan[text] else '')
        rows.append(_entry(f'{section}:{index}:{_sha(text)}', text, author, status='current',
                           requires_approval=bool(lan[text]), reason=reason))
    return rows


def relationship_entries(items):
    rows = []
    for item in items or []:
        if not isinstance(item, dict) or item.get('status') == 'outdated':
            continue
        source, locked = str(item.get('source') or 'character'), bool(item.get('locked'))
        reason = 'locked by the user' if locked else ('written by the user; needs their approval' if source == 'user' else '')
        rows.append(_entry(str(item.get('id') or ''), str(item.get('text') or ''),
                           str(item.get('authored_by') or ('user' if source == 'user' else 'character')),
                           status=str(item.get('status') or ''), sources=item.get('sources') or (),
                           locked=locked, editable=not locked, requires_approval=source == 'user' and not locked,
                           reason=reason, source=source))
    return rows


def ongoing_entries(items):
    rows = []
    for item in items or []:
        if not isinstance(item, dict) or item.get('status') not in ('active', 'uncertain'):
            continue
        lan = bool(item.get('lan_text') or item.get('lan_completed'))
        rows.append(_entry(str(item.get('id') or ''), str(item.get('text') or ''),
                           'user' if item.get('lan_text') else 'character',
                           status=str(item.get('status') or ''), sources=item.get('sources') or (),
                           requires_approval=lan, reason='written by the user; needs their approval' if lan else ''))
    return rows


def manifest_entries(data, section):
    block = data.get(section) or {}
    if section in ('facts', 'growth'):
        return text_entries(section, block)
    return (relationship_entries if section == 'relationship' else ongoing_entries)(block.get('items') or [])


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
    def _section_bytes(self, data, section):
        if section in SECTIONS:
            return _bytes((data.get(section) or {}).get('text', ''))
        if section in _ITEM_LIVE_STATUSES:
            live = _ITEM_LIVE_STATUSES[section]
            return sum(_bytes(it.get('text', '')) for it in ((data.get(section) or {}).get('items') or [])
                       if isinstance(it, dict) and it.get('status') in live)
        return 0

    def section_budget_status(self, data=None):
        data = self._load() if data is None else data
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

    def rewrite_dream_section(self, section, old_text, new_text, *, status='uncertain', sources=(), idempotency_key=None, if_current=None):
        name = 'profile_replace'
        if section not in ('facts', 'growth') or not isinstance(old_text, str) or not isinstance(new_text, str):
            return 'Dream rewrite needs facts or growth and complete text.', '被拒绝', {'code': 'rejected'}
        args = {'section': section, 'old_text': old_text, 'new_text': new_text,
                'status': status, 'sources': list(sources), 'full_section': True,
                **({'idempotency_key': idempotency_key} if idempotency_key is not None else {})}
        with self.lock:
            try:
                data = self._load()
                key, fingerprint = self._operation_identity(name, args)
                replayed = self._idempotent_result(data, key, fingerprint)
            except UserError as exc:
                return str(exc), '被拒绝', {'code': 'rejected'}
            if replayed is not None:
                message, state, _ = self._capacity_receipt(data, section, replayed)
                return message, state, {'code': 'accepted'}
            before = data[section]['text']
            if before != old_text:
                return 'Section changed since the request; nothing was changed.', '被拒绝', {'code': 'conflict_stale'}
            after = re.sub(r'\n{3,}', '\n\n', new_text).strip()
            old_parts, new_parts = Counter(_paragraphs(before)), Counter(_paragraphs(after))
            if _owned_paragraphs(data[section].get('lan_text'), old_parts) - new_parts:
                return identity_text('Cannot replace text saved by {user_name}.', self.cfg), '被拒绝', {'code': 'blocked_sovereignty'}
            if error := self._automatic_write_error(data, '\n\n'.join((new_parts - old_parts).elements())):
                return error, '被拒绝', {'code': 'blocked_sovereignty'}
            before_bytes, old_data = self._section_bytes(data, section), deepcopy(data)
            data[section].update(text=after, updated_at=now())
            after_bytes, limit = self._section_bytes(data, section), self.section_budgets[section]
            if after_bytes > limit and after_bytes > before_bytes:
                return _full_section(section, before_bytes, after_bytes, limit), '被拒绝', {'code': 'rejected_budget'}
            result = ('Saved. It takes effect from the next request.', '成功', name)
            if key is not None:
                self._remember_idempotent(data, key, fingerprint, result,
                                          guard={'kind': 'section_text', 'section': section, 'text': _norm_text(after)})
            if if_current and not if_current():
                return 'Evidence changed.', '被拒绝', {'code': 'stale_evidence'}
            self._commit_with_version(name, old_data, data, sources=sources)
            message, state, _ = self._capacity_receipt(data, section, result)
            return message, state, {'code': 'accepted'}

    # ---------------------------------------------------------------- read

    def profile_manifest(self, args=None):
        section = (args if isinstance(args, dict) else {}).get('section')
        if section is not None and section not in ALL_SECTIONS:
            return 'section must be facts, growth, relationship or ongoing.', '被拒绝', 'profile_sheet'
        try:
            data = self._load()
        except UserError as exc:
            return str(exc), '被拒绝', 'profile_sheet'
        sections = {}
        for name in ([section] if section else ALL_SECTIONS):
            block, limit, used, entries = data.get(name) or {}, self.section_budgets[name], self._section_bytes(data, name), manifest_entries(data, name)
            sections[name] = {
                'used_bytes': used, 'max_bytes': limit, 'remaining_bytes': max(0, limit - used),
                'updated_at': block.get('updated_at', ''), 'entries': entries,
                **({'note': 'No entry here can be changed by you right now; there is nothing to merge or shorten.'}
                   if not any(row['editable'] for row in entries) else {}),
            }
        return json.dumps({'sections': sections}, ensure_ascii=False), '成功', 'profile_sheet'

    # ---------------------------------------------------------------- write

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
        item = next((r for r in block.get('items') or [] if isinstance(r, dict) and r.get('id') == item_id), None)
        base = {'section': 'ongoing', 'updated_at': block.get('updated_at', ''), 'fingerprint': _fingerprint(data, 'ongoing')}
        if item is None:
            return {'ok': True, 'needs_approval': False, 'base': base, 'summary': '', 'diff': ''}
        changes, protected, current = [], [], str(item.get('text') or '')
        if action == 'update':
            text = args.get('text')
            if isinstance(text, str) and text.strip() and text.strip() != current:
                changes.append(f'update {item_id}: {current} -> {text.strip()}')
                if item.get('lan_text'):
                    protected.append(current)
            if args.get('status') in ('active', 'uncertain') and item.get('lan_completed'):
                protected.append(current)
                changes.append(f'reopen {item_id}: {current}')
        elif action == 'reopen' and item.get('lan_completed'):
            protected.append(current)
            changes.append(f'reopen {item_id}: {current}')
        protected = list(dict.fromkeys(p for p in protected if p))
        return {
            'ok': True, 'base': base, 'needs_approval': bool(protected), 'protected': protected,
            'summary': f'{action} {item_id}', 'diff': '\n'.join(changes),
            'approval_prompt': identity_text('{character_name} wants to change text {user_name} wrote in ', self.cfg) + 'ongoing:',
            'approval_message': f'Nothing changed. This would change text written by {self._user_name()}. She has to approve it first.',
        }

    def save_ongoing(self, items, expected_updated_at=None, force=False):
        if not isinstance(items, list):
            raise UserError('ongoing 必须是条目列表。')
        with self.lock:
            data = self._load()
            if not force and expected_updated_at and data['ongoing'].get('updated_at') != expected_updated_at:
                raise UserError('你打开之后 ongoing 又改过；请先刷新，或用“覆盖他的版本”保存。')
            before, before_bytes, block = deepcopy(data), self._section_bytes(data, 'ongoing'), data['ongoing']
            self._validate_items(items)
            stamp = now()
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
                elif previous.get('lan_text'):
                    item['lan_text'] = True
                if item['status'] == 'completed':
                    if previous.get('status') != 'completed' or previous.get('lan_completed'):
                        item['lan_completed'] = True
                    if not isinstance(item.get('completed_at'), str):
                        item['completed_at'] = stamp
                else:
                    item.pop('lan_completed', None)
            block.update(items=list(revised.values()), updated_at=stamp)
            self._retire_rebutted_items(data, stamp)
            self._check_section_budget(data, 'ongoing', before_bytes=before_bytes)
            self._commit_with_version('save_ongoing', before, data)
            return data

    def _validate_items(self, items):
        seen = set()
        for idx, item in enumerate(items, 1):
            if not isinstance(item, dict):
                raise UserError(f'ongoing 第 {idx} 条不是对象。')
            if not isinstance(item.get('id'), str) or not item['id']:
                raise UserError(f'ongoing 第 {idx} 条缺少 id。')
            if item['id'] in seen:
                raise UserError(f'ongoing id 重复：{item["id"]}。')
            seen.add(item['id'])
            if not isinstance(item.get('text'), str) or not item['text'].strip():
                raise UserError(f'ongoing 第 {idx} 条正文为空。')
            if item.get('status') not in ('active', 'uncertain', 'completed'):
                raise UserError(f'ongoing 第 {idx} 条状态无效。')
            sources = item.get('sources', [])
            if not isinstance(sources, list) or not all(isinstance(s, str) for s in sources):
                raise UserError(f'ongoing 第 {idx} 条来源无效。')
            for key in ('created_at', 'updated_at', 'last_verified_at', 'completed_at'):
                if key in item and not isinstance(item[key], str):
                    raise UserError(f'ongoing 第 {idx} 条 {key} 无效。')

    def _invoke_ongoing(self, args, operation_id=None, allow_protected=False,
                        expected_updated_at=None, expected_fingerprint=None):
        action, text, item_id, sources = args.get('action'), args.get('text'), args.get('id'), args.get('sources', [])
        if not isinstance(sources, list) or not all(isinstance(s, str) for s in sources):
            return 'sources must be a list of strings.', '被拒绝', 'ongoing'
        if action == 'list':
            return self._list_ongoing(args)
        with self.lock:
            data = self._load()
            try:
                key, fingerprint = self._operation_identity('ongoing_update', args, operation_id)
                replayed = self._idempotent_result(data, key, fingerprint)
            except UserError as exc:
                return str(exc), '被拒绝', 'ongoing'
            if replayed is not None:
                return self._capacity_receipt(data, 'ongoing', (*replayed[:2], 'ongoing'))
            if (expected_updated_at is not None or expected_fingerprint is not None) and (
                    data['ongoing'].get('updated_at') != expected_updated_at or _fingerprint(data, 'ongoing') != expected_fingerprint):
                return 'The section changed after you read it. Nothing was changed; read profile_sheet again and retry.', '被拒绝', 'ongoing'
            before, before_bytes, items, stamp = deepcopy(data), self._section_bytes(data, 'ongoing'), data['ongoing']['items'], now()
            if action == 'add':
                if not isinstance(text, str) or not text.strip():
                    return 'text must be a non-empty string.', '被拒绝', 'ongoing'
                if error := self._automatic_write_error(data, text.strip()):
                    return error, '被拒绝', 'ongoing'
                item = {'id': uuid.uuid4().hex[:12], 'text': text.strip(), 'status': 'active', 'sources': sources,
                        'created_at': stamp, 'updated_at': stamp, 'last_verified_at': stamp}
                items.append(item)
                message = f'Added ongoing {item["id"]}.'
            elif action in ('update', 'complete', 'reopen'):
                if not isinstance(item_id, str) or not item_id:
                    return 'id is required for this action.', '被拒绝', 'ongoing'
                item = next((row for row in items if row['id'] == item_id), None)
                if item is None:
                    return f'No ongoing item with id {item_id}.', '被拒绝', 'ongoing'
                if action == 'reopen' or (action == 'update' and args.get('status') in ('active', 'uncertain')):
                    error = self._automatic_write_error(data, item['text'])
                    if (item.get('lan_completed') and not allow_protected) or error:
                        return error or identity_text('This task was completed by {user_name}.', self.cfg), '被拒绝', 'ongoing'
                if action == 'update':
                    if text is not None:
                        if not isinstance(text, str) or not text.strip():
                            return 'text must be a non-empty string.', '被拒绝', 'ongoing'
                        if text.strip() != item['text']:
                            error = self._automatic_write_error(data, text.strip())
                            if (item.get('lan_text') and not allow_protected) or error:
                                return error or identity_text('This task text was saved by {user_name}.', self.cfg), '被拒绝', 'ongoing'
                            item['text'] = text.strip()
                    if sources:
                        item['sources'] = sources
                    if args.get('status') in ('active', 'uncertain'):
                        item['status'] = args['status']
                    if text is None and not sources and not args.get('status'):
                        return 'Nothing to update: pass text, sources and/or status.', '被拒绝', 'ongoing'
                elif action == 'complete':
                    item.update(status='completed', completed_at=stamp)
                else:
                    item['status'] = 'active'
                    item.pop('completed_at', None)
                item['updated_at'] = stamp
                message = f'Ongoing {item_id} is now {item["status"]}.'
            else:
                return 'action must be add, update, complete, reopen or list.', '被拒绝', 'ongoing'
            after_bytes, limit = self._section_bytes(data, 'ongoing'), self.section_budgets['ongoing']
            if after_bytes > limit and after_bytes > before_bytes:
                return _full_section('ongoing', before_bytes, after_bytes, limit, 'ongoing (complete or shorten an item)'), '被拒绝', 'ongoing'
            data['ongoing']['updated_at'] = stamp
            result = (message, '成功', 'ongoing')
            if key is not None:
                self._remember_idempotent(data, key, fingerprint, result,
                                          guard={'kind': 'ongoing_item', 'id': item['id'], 'status': item['status'], 'text': _norm_text(item['text'])})
            self._commit_with_version(f'ongoing_{action}', before, data)
            return self._capacity_receipt(data, 'ongoing', result)

    def _list_ongoing(self, args):
        status, offset = args.get('status') or 'completed', args.get('offset', 0)
        if status not in ('completed', 'active', 'uncertain', 'all'):
            return 'status must be completed, active, uncertain or all.', '被拒绝', 'ongoing'
        try:
            data = self._load()
        except UserError as exc:
            return str(exc), '被拒绝', 'ongoing'
        if type(offset) is not int or offset < 0:
            return 'offset must be a non-negative integer.', '被拒绝', 'ongoing'
        return format_ongoing_history(data['ongoing']['items'], status, offset), '成功', 'ongoing'

    def profile_edit(self, args, *, approval_preview=False, approved_base=None, dream=False, if_current=None):
        def refused(msg, code='rejected'):
            return msg, '被拒绝', ({'code': code} if dream else 'jot_about_lan')

        if not isinstance(args, dict):
            return refused('arguments must be an object.')
        section, ops = args.get('section'), args.get('ops')
        if section not in EDIT_SECTIONS:
            return refused('section must be facts, growth or relationship.')
        if not isinstance(ops, list) or not 1 <= len(ops) <= 20:
            return refused('ops must be a list of 1 to 20 changes.')
        allow_protected = approved_base is not None
        with self.lock:
            try:
                data = self._load()
            except UserError as exc:
                return refused(str(exc))
            block = data[section]
            if allow_protected:
                # Reject stale approvals if the protected section changed between preview and commit.
                stale_base = (
                    section != approved_base.get('section')
                    or block.get('updated_at', '') != approved_base.get('updated_at')
                    or _fingerprint(data, section) != approved_base.get('fingerprint')
                )
                if stale_base:
                    return refused(
                        'The section changed after you read it. Nothing was changed; read profile_sheet again and retry.',
                        'conflict_stale',
                    )
            plan = self._plan_edit(data, args, allow_protected=allow_protected)
            if plan.get('error'):
                return refused(plan['error'], plan.get('code', 'rejected'))
            if plan['needs_approval']:
                if approval_preview:
                    return {**{k: plan[k] for k in ('summary', 'diff', 'approval_prompt', 'approval_message')},
                            'base': {'section': section, 'updated_at': block.get('updated_at', ''), 'fingerprint': _fingerprint(data, section)}}
                return refused(plan['approval_message'], 'blocked_sovereignty')
            result, sources = self._edit_receipt(plan, allow_protected), ()
            if section == 'facts':
                refs = [ref for op in ops for ref in (op.get('sources') or []) if isinstance(ref, str) and ref.startswith('chat:')]
                if refs:
                    sources = [row['id'] for row in self._evaluate_sources(refs)['raw_origins']]
                    if set(refs) - set(sources):
                        return refused('Use a chat reference from a real user message. Nothing was changed.')
            if if_current and not if_current():
                return refused('Evidence changed.', 'stale_evidence')
            self._commit_with_version('profile_edit', data, plan['data'], sources=sources)
            if not dream:
                return result
            old_ids = {row['id'] for row in data['relationship']['items']}
            item = next((row for row in plan['data']['relationship']['items']
                         if row['id'] not in old_ids and row.get('status') != 'outdated'), None)
            return result[0], result[1], {'code': 'accepted', 'item': item}

    # ---------------------------------------------------------------- planning

    def _plan_edit(self, data, args, allow_protected):
        section, ops, work = args.get('section'), args.get('ops'), deepcopy(data)
        return self._plan_relationship(work, ops, allow_protected) if section == 'relationship' else self._plan_section(work, section, ops, allow_protected)

    def _plan_section(self, work, section, ops, allow_protected):
        block, before, limit = work.get(section) or {}, self._section_bytes(work, section), self.section_budgets[section]
        originals = [{'text': text, 'lan': False} for text in _paragraphs(block.get('text'))]
        remaining_lan = _owned_paragraphs(block.get('lan_text'), Counter(e['text'] for e in originals))
        for entry in originals:
            entry['lan'] = bool(remaining_lan[entry['text']])
        removed, replaced, additions, changes, protected = set(), {}, [], [], []
        for op in ops:
            if not isinstance(op, dict) or op.get('op') not in ('add', 'replace', 'retire'):
                return {'error': 'Each op needs op = add, replace or retire. Nothing was changed.'}
            kind = op['op']
            if kind == 'add':
                text = op.get('text')
                parts = _paragraphs(text) if isinstance(text, str) else []
                if not parts:
                    return {'error': 'add needs non-empty text. Nothing was changed.'}
                for part in parts:
                    if error := self._automatic_write_error(work, part):
                        return {'error': error + ' Nothing was changed.', 'code': 'blocked_sovereignty'}
                additions.extend({'text': part, 'lan': False} for part in parts)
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
                parts = _paragraphs(text) if isinstance(text, str) else []
                if not parts:
                    return {'error': 'replace needs non-empty text. Nothing was changed.'}
                for part in parts:
                    if error := self._automatic_write_error(work, part):
                        return {'error': error + ' Nothing was changed.', 'code': 'blocked_sovereignty'}
                if target['lan'] and parts != [target['text']]:
                    protected.append(target['text'])
                replaced[index] = [{'text': part, 'lan': target['lan']} for part in parts]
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
        after_text = '\n\n'.join(e['text'] for e in entries)
        after = _bytes(after_text)
        if after > limit and after > before:
            return {'error': self._budget_error(section, before, after, limit), 'code': 'rejected_budget'}
        work[section].update(text=after_text, lan_text=[e['text'] for e in entries if e['lan']], updated_at=now())
        return self._plan_result(work, section, ops, before, after, limit, list(dict.fromkeys(protected)), allow_protected, changes=changes)

    def _plan_relationship(self, work, ops, allow_protected):
        block = work.get('relationship') or {}
        items = block.setdefault('items', [])
        current = {str(it.get('id')): it for it in items if isinstance(it, dict) and it.get('status') != 'outdated'}
        before, limit = self._section_bytes(work, 'relationship'), self.section_budgets['relationship']
        protected, notes, changes, superseding = [], [], [], []
        for op in ops:
            if not isinstance(op, dict) or op.get('op') not in ('add', 'replace', 'retire'):
                return {'error': 'Each op needs op = add, replace or retire. Nothing was changed.'}
            kind = op['op']
            if kind == 'add':
                text = op.get('text').strip() if isinstance(op.get('text'), str) else ''
                if not text:
                    return {'error': 'add needs non-empty text. Nothing was changed.'}
                if any(_norm_text(r.get('text')) == _norm_text(text) for r in current.values()):
                    return {'error': 'An identical current relationship note already exists. Nothing was changed.'}
                status = op.get('status') if op.get('status') in ('confirmed', 'uncertain') else 'uncertain'
                sources = op.get('sources') if isinstance(op.get('sources'), list) else []
                if not all(isinstance(r, str) for r in sources):
                    return {'error': 'sources must be a list of strings. Nothing was changed.'}
                provenance = self._relationship_provenance(status, sources, claim_text=text, data=work)
                if error := self._automatic_write_error(work, text, source=provenance['source']):
                    return {'error': error + ' Nothing was changed.', 'code': 'blocked_sovereignty'}
                item = self._new_relationship_item(text, provenance, notes)
                items.append(item)
                current[item['id']] = item
                changes.append('add: ' + text)
                continue
            item_id, target = op.get('id'), current.get(op.get('id'))
            if target is None:
                return {'error': f'No current relationship note with id {item_id}. Nothing was changed.'}
            if target.get('locked'):
                return {'error': f'{item_id} is locked by {self._user_name()}. Nothing was changed.', 'code': 'blocked_sovereignty'}
            if kind == 'retire':
                if target.get('source') == 'user':
                    protected.append(target.get('text', ''))
                changes.append(f'retire {item_id}: {target.get("text", "")}')
                target.update(status='outdated', updated_at=now())
                current.pop(item_id, None)
                notes.append(f'Retired {item_id}.')
                continue
            text = op.get('text').strip() if isinstance(op.get('text'), str) else ''
            if not text:
                return {'error': 'replace needs non-empty text. Nothing was changed.'}
            inherit_ids = op.get('inherit_from') or []
            if not isinstance(inherit_ids, list) or not all(isinstance(r, str) for r in inherit_ids):
                return {'error': 'inherit_from must be a list of ids. Nothing was changed.'}
            inherited = [target]
            for ref in dict.fromkeys(r for r in inherit_ids if r != item_id):
                if (row := current.get(ref)) is None:
                    return {'error': f'No current relationship note with id {ref}. Nothing was changed.'}
                inherited.append(row)
            protected.extend(r.get('text', '') for r in inherited if r.get('source') == 'user')
            replacement, note = self._replacement(target, inherited, text, op, work)
            if replacement.get('error'):
                return {**replacement, 'error': replacement['error'] + ' Nothing was changed.'}
            new_item = replacement['item']
            items.append(new_item)
            current[new_item['id']] = new_item
            changes.append(f'replace {item_id}: {target.get("text", "")} -> {text}')
            superseding.append((new_item['id'], [r for r in inherit_ids if r != item_id]))
            target.update(status='outdated', updated_at=now(), superseded_by=new_item['id'])
            current.pop(item_id, None)
            notes.append(note)
        by_id = {it['id']: it for it in items if isinstance(it, dict) and 'id' in it}
        for new_id, refs in superseding:
            for ref in refs:
                if (row := by_id.get(ref)) and row.get('status') == 'outdated' and not row.get('superseded_by'):
                    row['superseded_by'] = new_id
        self._validate_relationship_items(items)
        after = self._section_bytes(work, 'relationship')
        if after > limit and after > before:
            return {'error': self._budget_error('relationship', before, after, limit), 'code': 'rejected_budget'}
        block['updated_at'] = now()
        return self._plan_result(work, 'relationship', ops, before, after, limit, list(dict.fromkeys(protected)), allow_protected, notes, changes=changes)

    @staticmethod
    def _make_rel_item(text, status, source, sources, *, evidence_state=None, missing_refs=(), stale=False):
        stamp = now()
        item = {'id': uuid.uuid4().hex[:12], 'text': text, 'status': status, 'source': source,
                'sources': sources, 'authored_by': 'character', 'created_at': stamp, 'updated_at': stamp}
        if evidence_state and evidence_state != 'none':
            item['evidence_state'] = evidence_state
        if missing_refs:
            item['missing_refs'] = list(missing_refs)
            item['stale_ref'] = True
        elif stale:
            item['stale_ref'] = True
        return item

    def _replacement(self, target, inherited, text, op, work):
        # A replacement may cite the edited message explicitly, but cannot inherit its old version.
        inherited_sources = sorted({ref for row in inherited for ref in row.get('sources', ())
                                    if not (ref.startswith('chat:') and ref in row.get('missing_refs', ()))})
        explicit = op.get('sources') if isinstance(op.get('sources'), list) and op.get('sources') else None
        requested = op.get('status') if op.get('status') in ('confirmed', 'uncertain') else None
        notes = []
        if explicit:
            if not all(isinstance(r, str) for r in explicit):
                return {'error': 'sources must be a list of strings.'}
            prov = self._relationship_provenance(requested or 'uncertain', explicit, claim_text=text, data=work)
            sources = sorted(set(prov['sources']) | set(inherited_sources))
            source = self._best_source([prov['source'], *(r.get('source') for r in inherited)])
            status = 'confirmed' if requested == 'confirmed' and prov['status'] == 'confirmed' and all(r.get('status') == 'confirmed' for r in inherited) else 'uncertain'
            evidence_state, missing_refs = prov.get('evidence_state'), prov.get('missing_refs') or []
            notes.append('Checked the new evidence reference.')
        else:
            source = self._best_source(r.get('source') for r in inherited)
            status = 'confirmed' if requested == 'confirmed' and inherited_sources and all(r.get('status') == 'confirmed' for r in inherited) else 'uncertain'
            sources = inherited_sources
            evidence_state = 'valid' if all(r.get('evidence_state') in (None, 'valid', 'none') for r in inherited) else 'partial_stale'
            missing_refs = sorted({ref for r in inherited for ref in (r.get('missing_refs') or [])})
            if inherited_sources:
                notes.append(f'Carried {len(inherited_sources)} source reference(s) from the notes being organized.')
        if source != 'user':
            if error := self._automatic_write_error(work, text, source=source, previous=target):
                return {'error': error, 'code': 'blocked_sovereignty'}
        item = self._make_rel_item(text, status, source, sources, evidence_state=evidence_state,
                                   missing_refs=missing_refs, stale=any(r.get('stale_ref') for r in inherited))
        return {'item': item}, ' '.join(notes) or f'Replaced {target.get("id")}.'

    def _new_relationship_item(self, text, provenance, notes):
        if provenance.get('status') == 'uncertain' and not provenance.get('sources'):
            notes.append('The new note is uncertain because no evidence was supplied.')
        return self._make_rel_item(text, provenance['status'], provenance['source'], provenance['sources'],
                                   evidence_state=provenance.get('evidence_state'), missing_refs=provenance.get('missing_refs') or ())

    @staticmethod
    def _best_source(values):
        return max(values, key=lambda v: SOURCE_RANK.get(v, 0), default='character') or 'character'

    def _plan_result(self, work, section, ops, before, after, limit, protected, allow_protected, notes=(), changes=()):
        protected = list(dict.fromkeys(p for p in protected if p))
        needs = bool(protected) and not allow_protected
        freed, change = _change_text(before, after)
        return {
            'data': work, 'section': section, 'before_bytes': before, 'after_bytes': after, 'limit': limit,
            'freed': freed, 'protected': protected, 'needs_approval': needs, 'allow_protected': allow_protected,
            'summary': f'{len(ops)} change(s) to {section}; {change}',
            'diff': '\n'.join(changes if changes else [f'- {p[:140]}' for p in protected[:5]]),
            'approval_message': (f'Nothing changed. This would replace text written by {self._user_name()}. She has to approve it first.' if needs else ''),
            'approval_prompt': identity_text('{character_name} wants to change text {user_name} wrote in ', self.cfg) + section + ':',
            'notes': list(notes), 'ops_count': len(ops),
        }

    def _edit_receipt(self, plan, allow_protected):
        _, change = _change_text(plan['before_bytes'], plan['after_bytes'])
        remaining = max(0, plan['limit'] - plan['after_bytes'])
        parts = [
            f"Saved {plan['ops_count']} change(s) in one save.",
            f"{plan['section']}: {plan['before_bytes']} → {plan['after_bytes']} UTF-8 bytes ({change}); {remaining} of {plan['limit']} remain.",
            *(('The user approved replacing her text.',) if allow_protected and plan['protected'] else ()),
            *(note for note in plan['notes'] if note),
        ]
        return ' '.join(parts), '成功', 'jot_about_lan'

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
            return None, f'{section} changed where {entry_id} points. Nothing was changed; read profile_sheet again.'
        return index, ''

    def _budget_error(self, section, before, after, limit):
        return (f'{section} is full: {before} of {limit} UTF-8 bytes used; this batch would reach {after}. '
                'Nothing was changed. Shorten or retire more entries in the same jot_about_lan call; profile_sheet lists their ids.')

    def _user_name(self):
        return user_name(self.cfg)

    def _capacity_receipt(self, data, section, result):
        used, limit = self._section_bytes(data, section), self.section_budgets[section]
        left, tool = max(0, limit - used), 'ongoing' if section == 'ongoing' else 'profile_sheet'
        hint = (f' Only {left} UTF-8 bytes remain in {section}; use {tool} to see what can be shortened or retired before writing more.'
                if left <= TIGHT_REMAINING_BYTES else '')
        message = re.sub(rf' {section}(?: is now \d+ of \d+ bytes;|: \d+ of \d+ bytes used\.)', '', result[0])
        return (f'{message} {section}: {used} of {limit} UTF-8 bytes used.' + hint, *result[1:])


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
