"""Dream's view of the profile and its one atomic relationship edit.

The payload keeps the entries Peter would see in profile_manifest: ids, exact text, author,
lock and the original sources. A revision may carry ids to retire, so a merge is one save.
"""

def relationship_rows(items):
    rows = []
    for item in items or []:
        if not isinstance(item, dict) or item.get('status') == 'outdated':
            continue
        text = str(item.get('text') or '')
        rows.append({
            'id': str(item.get('id') or ''),
            'text': text,
            'status': str(item.get('status') or ''),
            'source': str(item.get('source') or 'character'),
            'locked': bool(item.get('locked')),
            'sources': list(item.get('sources') or []),
            'bytes': len(text.encode('utf-8')),
        })
    return rows


def ongoing_rows(items):
    rows = []
    for item in items or []:
        if not isinstance(item, dict) or item.get('status') not in ('active', 'uncertain'):
            continue
        rows.append({
            'id': str(item.get('id') or ''),
            'text': str(item.get('text') or ''),
            'status': str(item.get('status') or ''),
            'author': 'user' if item.get('lan_text') else 'character',
            'sources': list(item.get('sources') or []),
        })
    return rows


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
        replace_old = str(row.get('replace_old_text') or '').strip()
        replace_id = str(row.get('replace_id') or '').strip()
        raw_retire = row.get('retire_ids') or []
        retire_ids = ([str(ref).strip() for ref in raw_retire[:8] if isinstance(ref, str) and ref.strip()]
                      if isinstance(raw_retire, list) else [])
        updates.append({
            'kind': kind,
            'section': section,
            'text': body if kind == 'rewrite' else body[:600],
            'replace_old_text': replace_old if kind == 'revision' else '',
            'replace_id': replace_id if kind == 'revision' else '',
            'retire_ids': retire_ids if kind == 'revision' else [],
            'reason': reason[:400],
            'evidence_refs': [ref.strip() for ref in refs[:12]],
            'claim_status': claim_status,
        })
    return updates


def add_relationship(profile, update, sources=(), status=None):
    op = {'op': 'add', 'text': update['text']}
    if sources:
        op['sources'] = list(sources)
    if status in ('confirmed', 'uncertain'):
        op['status'] = status
    result = profile.invoke('profile_edit', {'section': 'relationship', 'ops': [op]})
    return result[0], result[1]


def apply_relationship(profile, update, sources=(), status=None):
    """One revision; when retire_ids is present, the whole merge is one atomic save."""
    replace_id = str(update.get('replace_id') or '').strip()
    if not replace_id:
        old = str(update.get('replace_old_text') or '').strip()
        if old:
            data = profile.read()
            replace_id = next((str(row.get('id')) for row in data['relationship']['items']
                               if row.get('status') != 'outdated'
                               and str(row.get('text') or '').strip() == old), '')
    if not replace_id:
        return 'No current relationship note matched the revision. Nothing was changed.', '被拒绝'
    retire_ids = [ref for ref in (update.get('retire_ids') or []) if ref and ref != replace_id]
    replace = {'op': 'replace', 'id': replace_id, 'text': update['text'],
               'inherit_from': retire_ids}
    if sources:
        replace['sources'] = list(sources)
        if status in ('confirmed', 'uncertain'):
            replace['status'] = status
    ops = [replace]
    ops.extend({'op': 'retire', 'id': ref} for ref in dict.fromkeys(retire_ids))
    result = profile.invoke('profile_edit', {'section': 'relationship', 'ops': ops})
    return result[0], result[1]
