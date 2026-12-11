"""Dream's view of the profile and its one atomic relationship edit.

The payload keeps the entries Peter would see in profile_manifest: ids, exact text, author,
lock and the original sources. A revision may carry ids to retire, so a merge is one save.
"""

from veil.brain.learned_evidence import SOURCE_REF, _norm_text


def parse_updates(raw_updates, max_updates, valid_sections):
    updates = []
    for row in raw_updates[:max_updates]:
        if not isinstance(row, dict):
            continue
        kind = str(row.get('kind') or 'new').strip()
        section = str(row.get('section') or '').strip()
        body = str(row.get('text') or '').strip()
        reason = str(row.get('reason') or '').strip()
        refs = row.get('evidence_refs')
        if (kind not in ('new', 'revision', 'rewrite') or section not in valid_sections
                or (section in ('facts', 'growth') and kind != 'rewrite')
                or (section == 'relationship' and kind not in ('new', 'revision')) or not body or not reason):
            continue
        if not isinstance(refs, list) or not all(isinstance(ref, str) and ref.strip() for ref in refs):
            continue
        claim_status = str(row.get('claim_status') or 'uncertain').strip()
        if claim_status not in ('evidence_backed', 'uncertain'):
            claim_status = 'uncertain'
        replace_id = str(row.get('replace_id') or '').strip()
        raw_retire = row.get('retire_ids') or []
        retire_ids = ([str(ref).strip() for ref in raw_retire[:8] if isinstance(ref, str) and ref.strip()]
                      if isinstance(raw_retire, list) else [])
        updates.append({
            'kind': kind,
            'section': section,
            'text': body if kind == 'rewrite' else body[:600],
            'replace_id': replace_id if kind == 'revision' else '',
            'retire_ids': retire_ids if kind == 'revision' else [],
            'reason': reason[:400],
            'evidence_refs': [ref.strip() for ref in refs[:12]],
            'claim_status': claim_status,
        })
    return updates


def apply_relationship(profile, update, sources=(), status=None):
    """Apply a new note or a revision with its retirements in one save."""
    op = {'op': 'add', 'text': update['text']}
    retire_ids = []
    if update['kind'] == 'revision':
        replace_id = update['replace_id']
        retire_ids = [ref for ref in (update.get('retire_ids') or []) if ref and ref != replace_id]
        op.update(op='replace', id=replace_id, inherit_from=retire_ids)
    if sources:
        op['sources'] = list(sources)
    if status in ('confirmed', 'uncertain') and (sources or op['op'] == 'add'):
        op['status'] = status
    ops = [op, *({'op': 'retire', 'id': ref} for ref in dict.fromkeys(retire_ids))]
    result = profile.invoke('profile_edit', {'section': 'relationship', 'ops': ops})
    return result[0], result[1]


def is_novel_text(candidate_text, existing_texts):
    norm = _norm_text(candidate_text)
    if not norm:
        return False
    for old in existing_texts:
        if not old:
            continue
        if _norm_text(old) == norm:
            return False
    return True

def expand_sources(refs, mem_by_id, *, section):
    """Keep only verifiable source references, never treat autonomy as user chat.

    For `relationship`, keep only user-origin-backed pointers while preserving the full
    `evidence_refs` in the consolidation log.
    """
    s3_sources = []
    seen = set()
    ev_has_user = {
        m['event_id']: bool(m['chat_refs'])
        for m in mem_by_id.values() if m.get('event_id')
    }

    def add(ref):
        if SOURCE_REF.fullmatch(ref) and ref not in seen:
            s3_sources.append(ref)
            seen.add(ref)

    for ref in refs:
        if ref.startswith('autonomy:'):
            continue
        if ref.startswith('chat:'):
            add(ref)
            continue
        if ref.startswith('event:'):
            ev_id = ref.split(':', 1)[1]
            if section != 'relationship' or ev_has_user.get(ev_id):
                add(ref)
            continue
        if ref.startswith('memory:'):
            mid = ref.split(':', 1)[1]
            mem = mem_by_id.get(mid)
            if mem:
                has_user = bool(mem['chat_refs'])
                if section != 'relationship' or has_user:
                    add(ref)
                    if mem['event_id']:
                        add('event:' + mem['event_id'])
                for cref in mem['chat_refs']:
                    add(cref)
            elif section != 'relationship':
                add(ref)
    return s3_sources[:8]
