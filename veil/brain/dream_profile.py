"""Dream's view of the profile and its one atomic relationship edit.

The payload keeps the entries Peter would see in profile_manifest: ids, exact text, author,
lock and the original sources. A revision may carry ids to retire, so a merge is one save.
"""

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
