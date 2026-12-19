"""P4: Read-only Brain overview, full searchable library, version diff, and optimistic-lock helpers.

Designed to stay cleanly decoupled from P6-S2 in-flight write modules so parallel branches do not conflict.
All direct database queries open brain.db with ?mode=ro URI.
"""
from __future__ import annotations

from collections import Counter
import hashlib
import json
import re
from pathlib import Path

from veil.brain.brain_growth import (compute_line_diff, growth_report_data, growth_statistics, memory_changes,
                                    _json_load, _versions_query)
from veil.brain.brain_health import load_latest_report, load_snapshots, period_state
from veil.brain.profile_maintenance import cognition_budget_for
from veil.core.agent_types import UserError
from veil.brain.storage.brain_writer import memory_edit_revision
from veil.brain.storage.brain_read import (connect_readonly as _ro_connect, event_choice_sql, memory_story, continuations_sql,
                                          stage_reason_sql, stage_reasons)


def _as_number(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _brain_db_path(hub):
    chat = getattr(hub, 'chat', None)
    memory = getattr(chat, 'memory', None)
    auth = getattr(memory, 'brain_authority', None)
    if auth is not None and getattr(auth, 'db_path', None):
        return Path(auth.db_path)
    cfg = getattr(chat, 'cfg', None)
    store = getattr(chat, 'store', None)
    if cfg is not None and store is not None:
        candidate = Path(store.root) / cfg.id / 'brain.db'
        if candidate.is_file():
            return candidate
    return None


def _consolidator_for(hub):
    return getattr(getattr(hub, 'chat', None), 'consolidation', None)


def consolidation_status(hub, *, runs_limit=12, experience_page=1, experience_limit=100):
    cons = _consolidator_for(hub)
    if cons is None:
        return {'available': False, 'error': '认知巩固模块未就绪'}
    try:
        return cons.status(runs_limit=runs_limit,
                           experience_page=experience_page,
                           experience_limit=experience_limit)
    except Exception as exc:
        return {'available': False, 'error': type(exc).__name__}


def set_consolidation_settings(hub, values, *, expected_revision=None):
    cons = _consolidator_for(hub)
    if cons is None:
        return {'ok': False, 'error': '认知巩固模块未就绪', 'status_code': 503}
    try:
        result = cons.update_settings(
            values if isinstance(values, dict) else {},
            expected_revision=expected_revision,
        )
    except Exception as exc:
        return {'ok': False, 'error': type(exc).__name__, 'status_code': 500}
    return {**result, 'status': cons.status()}


def run_consolidation(hub, *, force=False):
    cons = _consolidator_for(hub)
    if cons is None:
        return {'ok': False, 'error': '认知巩固模块未就绪', 'status_code': 503}
    try:
        result = cons.run_once(trigger='manual', force=bool(force))
    except Exception as exc:
        return {'ok': False, 'error': type(exc).__name__, 'status_code': 500}
    return {**result, 'consolidation': cons.status()}


def memory_sha256(hub, memory_id, *, full=False):
    db = _brain_db_path(hub)
    if db is None or not db.is_file():
        return None
    conn = _ro_connect(db)
    try:
        conn.execute('BEGIN DEFERRED')
        row = conn.execute('SELECT body, title, why_remembered FROM memories WHERE id=?',
                           (memory_id,)).fetchone()
        if row is None:
            return None
        event = memory_story(conn, memory_id)
        body = (event[1] if event else None) or row['body'] or ''
        return memory_edit_revision(body, row['title'], row['why_remembered']) if full else hashlib.sha256(body.encode('utf-8')).hexdigest()
    finally:
        conn.close()


def library(hub, query_params):
    """Serve full searchable, filterable, sortable, paginated P4 Memory Library from brain.db."""
    db = _brain_db_path(hub)
    exact_id = query_params.get('id', [''])[0]
    q = (query_params.get('q', [''])[0] or '').strip().casefold()
    status = (query_params.get('status', ['active'])[0] or 'active').strip()
    kind = (query_params.get('kind', ['all'])[0] or 'all').strip()
    source = (query_params.get('source', ['all'])[0] or 'all').strip()
    sort = (query_params.get('sort', ['updated'])[0] or 'updated').strip()
    try:
        limit = max(1, min(200, int(query_params.get('limit', ['100'])[0] or 100)))
    except ValueError:
        limit = 100
    try:
        offset = min(2**63 - 1, max(0, int(query_params.get('offset', ['0'])[0] or 0)))
    except ValueError:
        offset = 0

    if db is None or not db.is_file():
        return {'items': [], 'total': 0, 'filtered': 0, 'source': 'unavailable'}

    recalled_counts = Counter()
    chat = getattr(hub, 'chat', None)
    if chat is not None and getattr(chat, 'store', None) and getattr(chat, 'cfg', None):
        # Either optional log can fail independently without hiding the cards or the other count.
        def tail(name):
            try:
                return chat.store.read_tail(f'{chat.cfg.id}/{name}', 200)
            except (OSError, ValueError, UserError):
                return ()

        recalled_counts.update(key for row in tail('context-log.jsonl')
                               if row.get('recall_basis') != 'preflight' for key in row.get('memory_ids') or ())
        for row in tail('recall-diagnostics.jsonl'):
            delivery = row.get('lifecycle') or {}
            if delivery.get('delivered'):
                recalled_counts.update(delivery.get('received') or ())

    conn = _ro_connect(db)
    try:
        conn.execute('BEGIN DEFERRED')
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        live = ' FROM memories m LEFT JOIN sidecar_state s ON s.memory_id=m.id WHERE m.is_tombstone=0 AND m.is_deleted=0'
        total = conn.execute('SELECT COUNT(*) FROM memories WHERE is_tombstone=0 AND is_deleted=0').fetchone()[0]
        params = dict(id=exact_id, limit=limit, offset=offset)
        title = "coalesce(nullif(m.title,''),nullif(m.name,''),m.id)"
        latest = "(SELECT MAX(time) FROM versions WHERE memory_id=m.id)" if 'versions' in tables else 'NULL'
        versions = "(SELECT COUNT(*) FROM versions WHERE memory_id=m.id)" if 'versions' in tables else '0'
        pending = "EXISTS(SELECT 1 FROM delete_requests WHERE memory_id=m.id AND status='pending')" if 'delete_requests' in tables else '0'
        confirmed = ("EXISTS(SELECT 1 FROM delete_requests WHERE request_id='confirmed:'||m.id AND status='pending')"
                     if 'delete_requests' in tables else '0')
        updated = f"max(coalesce(m.created,''),coalesce({latest},''),coalesce(CASE WHEN json_valid(s.sources_json) THEN CAST(json_extract(s.sources_json,'$[#-1].time') AS TEXT) END,''))"
        def channel(edited, after, raw):
            sources = _json_load(raw, [])
            return 'lan' if edited and not after else 'experience' if isinstance(sources, list) and any(
                isinstance(r, dict) and r.get('via') in ('experience', 'experience-rewrite') for r in sources) else 'chat'
        conn.create_function('channel', 3, channel, deterministic=True)
        conn.create_function('recalled', 1, lambda mid: recalled_counts[mid], deterministic=True)
        conn.create_function('importance_value', 1, _as_number, deterministic=True)
        event_schema = dict(cols={r[1] for r in conn.execute('PRAGMA table_info(events)')}, has_meta='meta' in tables)
        if exact_id:
            ids, filtered = [exact_id], 1
        else:
            terms = [condition for condition in (
                {'active': "m.bucket IS NOT 'archive'", 'archived': "m.bucket='archive'", 'locked': 's.locked',
                 'pending_vector': "coalesce(nullif(m.vector_state,''),'ready')!='ready'"}.get(status),
                'm.pinned' if kind == 'pinned' else None,
                'channel(s.lan_edited,s.peter_after_lan,s.sources_json)=:source' if source != 'all' else None) if condition]
            params['source'] = source
            if q or kind in ('event_link', 'fragment'):
                def selected(field):
                    if 'events' not in tables:
                        return 'NULL'
                    return '(' + event_choice_sql(conn, (field,), 'memory_id=m.id', **event_schema) + ' LIMIT 1)'
                eid = selected('event_id')
                if kind == 'event_link':
                    terms.append(f'{eid} IS NOT NULL')
                if q:
                    conn.create_function('trimmed', 1, lambda v: (v or '').strip(), deterministic=True)
                if kind == 'fragment':
                    conn.create_function('trimmed_length', 1, lambda v: len((v or '').strip()), deterministic=True)
                    terms.extend(('NOT coalesce(m.pinned,0)', 'trimmed_length(m.why_remembered)=0',
                                  f'{eid} IS NULL', 'trimmed_length(m.body)<40'))
                if q:
                    conn.create_function('matches', 4, lambda t, w, b, i: q in f"{t} {(w or '').strip()} {(b or '').strip()} {i}".casefold(), deterministic=True)
                    why = f"coalesce(nullif(trimmed(m.why_remembered),''),{stage_reason_sql(conn,eid)})"
                    # Search the very same visible text the selected page will render.
                    body = f"coalesce(nullif({selected('story')},''),m.body)"
                    terms.append(f'matches({title},{why},{body},m.id)')
                    # ASCII letters with Unicode casefold expansions and characters that
                    # can span fields are not safe trigram witnesses. The final predicate stays exact.
                    anchor = re.search(r'[bcdegmopqruvxz0-9\u3400-\u4dbf\u4e00-\u9fff]{3}', q)
                    if anchor and 'library_memories' in tables:
                        params['anchor'] = '"' + anchor[0] + '"'
                        terms.append("""m.id IN (
                            SELECT m.id FROM library_memories f JOIN memories m ON m.rowid=f.rowid WHERE library_memories MATCH :anchor
                            UNION SELECT e.memory_id FROM library_events f JOIN events e ON e.rowid=f.rowid WHERE library_events MATCH :anchor
                            UNION SELECT e.memory_id FROM library_event_stages f JOIN event_stages s ON s.rowid=f.rowid
                                  JOIN events e ON e.event_id=s.event_id WHERE library_event_stages MATCH :anchor)""")
            matched = live + ''.join(' AND ' + term for term in terms)
            order = {'created': "coalesce(m.created,'') DESC", 'importance': f'importance_value(m.importance) DESC,{updated} DESC',
                     'recalled': f'recalled(m.id) DESC,{updated} DESC'}.get(sort, updated + ' DESC')
            found = conn.execute('SELECT m.id,count(*) OVER()' + matched
                                 + f' ORDER BY {order},m.rowid LIMIT :limit OFFSET :offset', params).fetchall()
            ids = [row[0] for row in found]
            filtered = found[0][1] if found else 0
            if not found and offset:
                filtered = conn.execute('SELECT count(*)' + matched, params).fetchone()[0]

        arg = json.dumps(ids)
        in_page = ' IN (SELECT value FROM json_each(?))'
        rows = conn.execute(f"""SELECT m.id, m.title, m.name, m.created, m.type, m.bucket, m.importance,
            m.pinned, m.why_remembered, m.vector_state, m.body, m.body_sha256, s.locked, s.sources_json,
            s.merged_into, s.lan_edited, s.peter_after_lan, {updated} AS updated,
            {versions} AS versions,{pending} AS pending,{confirmed} AS confirmed_delete""" + live + ' AND m.id' + in_page, (arg,)).fetchall()
        by_id = {row['id']: row for row in rows}
        events = {}
        if ids and 'events' in tables:
            sql = event_choice_sql(conn, ('memory_id','event_id','title','story'), 'memory_id' + in_page, **event_schema)
            for mid, eid, label, story in conn.execute(sql, (arg,)):
                events.setdefault(mid, (eid, label or eid, story))
        reasons = stage_reasons(conn, [event[0] for event in events.values()])
        links, back = {}, {}
        if rows:
            edges = continuations_sql(conn, has_meta='meta' in tables)
            for mid, label, dest, dest_label in conn.execute(f'''WITH page AS (SELECT value FROM json_each(?)),
                edges AS NOT MATERIALIZED ({edges}), adjacent AS (
                    SELECT * FROM edges WHERE memory_id IN page
                    UNION ALL
                    SELECT * FROM edges WHERE target_id IN page AND memory_id NOT IN page)
                SELECT m.id,{title},d.id,coalesce(nullif(d.title,''),nullif(d.name,''),d.id)
                FROM adjacent a JOIN memories m ON m.id=a.memory_id JOIN memories d ON d.id=a.target_id
                WHERE NOT (m.is_deleted OR m.is_tombstone OR d.is_deleted OR d.is_tombstone)
                ORDER BY m.rowid,a.ord''', (arg,)):
                if mid in by_id:
                    links.setdefault(mid, []).append({'memory_id': dest, 'title': dest_label})
                if dest in by_id:
                    back.setdefault(dest, []).append({'memory_id': mid, 'title': label})
        items = []
        for mid in ids:
            if (r := by_id.get(mid)) is None:
                continue
            eid, label, story = events.get(mid, (None,None,None))
            body = story or r['body'] or ''
            sources = _json_load(r['sources_json'], [])
            items.append(dict(memory_id=mid, title=r['title'] or r['name'] or mid, created=r['created'] or '',
                updated_at=r['updated'], kind=r['type'] or '', bucket=r['bucket'] or 'dynamic', importance=r['importance'] if r['importance'] is not None else '',
                pinned=bool(r['pinned']), archived=r['bucket']=='archive', locked=bool(r['locked']), vector_state=r['vector_state'] or 'ready',
                merged_into=r['merged_into'], delete_pending=bool(r['pending']),
                confirmed_delete=bool(r['confirmed_delete']), lan_edited=r['lan_edited'], peter_after_lan=r['peter_after_lan'],
                why=(r['why_remembered'] or '').strip() or reasons.get(eid,''), recalled=recalled_counts[mid],
                version_count=r['versions'], source_channel=channel(r['lan_edited'],r['peter_after_lan'],r['sources_json']),
                event={'event_id':eid,'title':label} if eid else None, links=links.get(mid,[]), continued_by=back.get(mid,[]),
                sources=sources[-5:] if isinstance(sources,list) else [], body=body.strip(), body_exact=body,
                sha256=r['body_sha256'] if r['body_sha256'] and not story else hashlib.sha256(body.encode()).hexdigest(),
                edit_revision=memory_edit_revision(body,r['title'],r['why_remembered'])))
        return dict(items=items, total=total, filtered=len(items) if exact_id else filtered,
                    offset=0 if exact_id else offset, limit=1 if exact_id else limit, source='brain.db')
    finally:
        conn.close()


def _overview_database(db):
    counts = {
        'active': 0, 'pinned': 0, 'archived': 0, 'tombstones': 0,
        'pending_vector': 0, 'events_total': 0, 'events_pending_story': 0, 'events_pending_review': 0,
        'week_added': 0, 'week_updated': 0,
        'by_bucket': {}, 'by_type': {},
    }
    activities = []

    if db is not None and db.is_file():
        conn = _ro_connect(db)
        try:
            conn.execute('BEGIN')
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if 'tombstones' in tables:
                counts['tombstones'] = conn.execute('SELECT COUNT(*) FROM tombstones').fetchone()[0]
            growth = growth_statistics(db, '30d', connection=conn)
            summary = growth['summary']
            counts.update(active=summary['total_active'], archived=summary['total_archived'],
                          by_bucket=summary['by_bucket'], by_type=summary['by_type'])
            if 'memories' in tables:
                pinned, pending = conn.execute("""
                    SELECT count(*) FILTER (WHERE pinned),
                           count(*) FILTER (WHERE coalesce(nullif(vector_state,''),'ready')!='ready')
                    FROM memories WHERE NOT coalesce(is_tombstone,0) AND NOT coalesce(is_deleted,0)
                                         AND bucket IS NOT 'archive'
                """).fetchone()
                counts.update(pinned=pinned, pending_vector=pending)

            if 'events' in tables:
                for er in conn.execute('SELECT event_id, payload_json FROM events'):
                    counts['events_total'] += 1
                    p = _json_load(er['payload_json'], {})
                    if p.get('story_pending'):
                        counts['events_pending_story'] += 1
                    if p.get('pending_review'):
                        counts['events_pending_review'] += 1

            journal = conn.execute(
                'SELECT time, operation, memory_id, detail_json, status FROM write_journal ORDER BY seq DESC LIMIT 12'
            ).fetchall() if 'write_journal' in tables else []
            ids = tuple(dict.fromkeys(jr['memory_id'] for jr in journal if jr['memory_id']))
            marks = ','.join('?' for _ in ids)
            mem_bodies = ({r['id']: dict(r) for r in conn.execute(
                f'SELECT id, title, body, why_remembered FROM memories WHERE id IN ({marks})', ids
            )} if ids and 'memories' in tables else {})
            ver_history = {}
            if ids and 'versions' in tables:
                sql = _versions_query(conn, where='memory_id = ?', order='time DESC, rowid DESC') + ' LIMIT 2'
                ver_history = {mid: [(row['content'] or '').strip() for row in conn.execute(sql, (mid,))]
                               for mid in ids}

            _OP_LABELS = {
                'add': '新增记忆',
                'create': '新增记忆',
                'insert': '新增记忆',
                'edit': '修订记忆',
                'update': '修订记忆',
                'panel_edit': '档案编辑',
                'archive': '移入归档',
                'unarchive': '恢复活跃',
                'restore': '恢复活跃',
                'merge': '合并记忆',
                'dream': '夜间整理',
                'experience': '经历提炼',
            }
            _STATUS_LABELS = {
                'ok': '已完成',
                'success': '已完成',
                'done': '已完成',
                'pending': '处理中',
                'failed': '未完成',
                'error': '异常',
            }
            _EVENT_KIND_LABELS = {
                'event-op': '事件整理',
                'event-update': '事件更新',
                'event-dream-report': '经历梳理',
            }

            for jr in journal:
                detail = _json_load(jr['detail_json'], {})
                op_raw = (jr['operation'] or '').strip()
                op_lower = op_raw.lower()
                if op_lower in ('noop', 'heartbeat', 'index_sync'):
                    continue
                mid = jr['memory_id'] or ''
                m_info = mem_bodies.get(mid, {})
                title_text = detail.get('title') or m_info.get('title') or mid or '记忆变更'
                op_label = _OP_LABELS.get(op_lower, '记忆变更')
                status_label = _STATUS_LABELS.get(str(jr['status'] or '').lower(), '已完成')
                source_label = detail.get('source') or ('经历整理' if 'experience' in op_lower else ('档案编辑' if 'panel' in op_lower else '日常对话'))

                # Compute version diff if available
                diff_lines = []
                curr_content = detail.get('content') or (m_info.get('body') or '').strip()
                vers = ver_history.get(mid, [])
                if vers:
                    prev_text = vers[0]
                    if len(vers) >= 2 and prev_text == curr_content:
                        prev_text = vers[1]
                    if prev_text and curr_content and prev_text != curr_content:
                        diff_lines = compute_line_diff(prev_text, curr_content)
                if not diff_lines and op_lower in ('add', 'create', 'insert') and curr_content:
                    diff_lines = [f'+ {ln}' for ln in curr_content.splitlines()[:8]]

                activities.append({
                    'time': jr['time'] or '',
                    'kind': op_lower or 'write',
                    'kind_label': op_label,
                    'title': f"{op_label} · {title_text}",
                    'meta': f"{source_label} · {status_label} · {jr['time'] or ''}",
                    'memory_id': mid,
                    'source': source_label,
                    'detail': detail.get('reason') or (m_info.get('why_remembered') or '').strip() or f'{op_label}已同步写入记忆库',
                    'content': curr_content,
                    'diff': diff_lines,
                })
            if 'event_ledger' in tables:
                for lr in conn.execute("SELECT at, kind, event_id, payload_json FROM event_ledger WHERE kind IN ('event-op','event-dream-report','event-update') ORDER BY id DESC LIMIT 6"):
                    payload = _json_load(lr['payload_json'], {})
                    k_label = _EVENT_KIND_LABELS.get(lr['kind'], '事件记录')
                    ev_title = payload.get('title') or lr['event_id'] or '共同经历'
                    status, fallback = '已完成', '事件时间线已更新'
                    if lr['kind'] == 'event-dream-report':
                        outcome = payload.get('outcome') or ('failed' if payload.get('error') else
                                                             'succeeded' if payload.get('fixed') is not None else '')
                        status, fallback = {
                            'succeeded': ('已完成', '本轮经历梳理已完成。'),
                            'pending': ('待处理', '仍有待处理的经历。'),
                            'partial': ('部分完成', '已处理部分经历，仍有事项待处理。'),
                            'failed': ('失败', '本轮经历梳理未完成。'),
                        }.get(outcome, ('结果未记录', '旧记录没有保存梳理结果。'))
                    ev_summary = payload.get('summary') or payload.get('note') or payload.get('action') or fallback
                    activities.append({
                        'time': lr['at'] or '',
                        'kind': 'event',
                        'kind_label': k_label,
                        'title': f"{k_label} · {ev_title}",
                        'meta': f"共同经历 · {status} · {lr['at'] or ''}",
                        'status_label': status,
                        'event_id': lr['event_id'] or '',
                        'source': '共同经历整理',
                        'detail': ev_summary,
                        'content': payload.get('story') or ev_summary,
                        'diff': [],
                    })
            activities.sort(key=lambda x: x.get('time', ''), reverse=True)
            activities = activities[:15]
        finally:
            conn.close()
    else:
        growth = growth_statistics(db, '30d')
    return counts, activities, growth


def overview(hub):
    """Aggregate read-only P4 overview: counts, 7d/30d trends, memory-layer status, activities, and health summary."""
    chat = getattr(hub, 'chat', None)
    cfg = getattr(chat, 'cfg', None)
    store = getattr(chat, 'store', None)
    db = _brain_db_path(hub)

    counts, activities, growth = _overview_database(db)
    g_days = growth.get('days') or []
    last7 = g_days[-7:]
    trend_7d = [
        {'label': d['label'], 'date': d['date'], 'added': d['added'], 'updated': d['updated']}
        for d in last7
    ]
    counts['week_added'] = sum(d['added'] for d in last7)
    counts['week_updated'] = sum(d['updated'] for d in last7)
    last28 = g_days[-28:]
    trend_30d = []
    for w in range(4):
        chunk = last28[w * 7:(w + 1) * 7]
        trend_30d.append({
            'label': f'第{w + 1}周',
            'added': sum(d['added'] for d in chunk),
            'updated': sum(d['updated'] for d in chunk),
        })

    experience = getattr(chat, 'experience', None)
    exp_status = experience.status() if experience is not None else {'enabled': False, 'available': False}
    judge = getattr(getattr(chat, 'memory', None), 'judge', None)
    judge_status = judge.status() if judge is not None else {'enabled': False, 'available': False}
    learned_status = chat.profile.status(with_text=True) if chat and getattr(chat, 'profile', None) and hasattr(chat.profile, 'status') else {}
    cognition_budget = cognition_budget_for(learned_status)

    layers = [
        {
            'id': 'core',
            'name': '核心记忆存储',
            'enabled': True,
            'ready': db is not None and db.is_file(),
            'running': True,
            'protected': True,
            'protected_reason': '核心记忆存储底座，关闭将导致记忆读写不可用',
            'tone': 'good',
            'status_text': '受保护 · 运行中',
            'detail': '主记忆库 · 读写正常',
        },
        {
            'id': 'vector',
            'name': '向量混合索引',
            'enabled': True,
            'ready': counts['pending_vector'] == 0,
            'running': True,
            'protected': True,
            'protected_reason': '与混合检索管线绑定，异常时自动切换关键词保底',
            'tone': 'warn' if counts['pending_vector'] else 'good',
            'status_text': f"待补索引 {counts['pending_vector']} 条" if counts['pending_vector'] else '受保护 · 就绪',
            'detail': '语义向量 + 关键词混合检索 · 降级自动保底',
        },
        {
            'id': 'experience',
            'name': '自动经历整理',
            'enabled': bool(exp_status.get('enabled')),
            'ready': bool(exp_status.get('available')),
            'running': bool(exp_status.get('enabled') and exp_status.get('available')),
            'protected': False,
            'tone': 'good' if exp_status.get('enabled') else '',
            'status_text': '已启用 · 就绪' if exp_status.get('enabled') else '已关闭',
            'detail': f"待整理 {exp_status.get('pending_chars', 0)} / {exp_status.get('min_chars', 3000)} 字 · 今日 ¥{exp_status.get('spent_today', '0')}",
            'toggle_key': 'experience',
        },
        {
            'id': 'judge',
            'name': '想起判官',
            'enabled': bool(judge_status.get('enabled')),
            'ready': bool(judge_status.get('available')) and not judge_status.get('breaker_open'),
            'running': bool(judge_status.get('enabled') and not judge_status.get('breaker_open')),
            'protected': False,
            'tone': 'warn' if judge_status.get('breaker_open') else ('good' if judge_status.get('enabled') else ''),
            'status_text': '已熔断暂停' if judge_status.get('breaker_open') else ('已启用 · 运行中' if judge_status.get('enabled') else '已关闭'),
            'detail': f"今日 ¥{judge_status.get('spent_today', '0')} · {'运行熔断中' if judge_status.get('breaker_open') else '状态正常'}",
            'toggle_key': 'judge',
        },
        {
            'id': 'cognition',
            'name': '关系底座与习得认知',
            'enabled': bool(learned_status.get('available', True)),
            'ready': bool(learned_status.get('available', True)) and not learned_status.get('capacity_degraded'),
            'running': True,
            'protected': True,
            'protected_reason': '每轮人格与关系上下文底座，受保护不可关闭',
            'tone': 'warn' if learned_status.get('capacity_degraded') else 'good',
            'status_text': '已启用 · 就绪 · 每轮注入',
            'detail': f"四区独立预算 {cognition_budget['used_bytes']} / {cognition_budget['max_bytes']} B",
            'budget_used': cognition_budget['used_bytes'],
            'budget_max': cognition_budget['max_bytes'],
        },
    ]

    mem = getattr(chat, 'memory', None)
    if mem is not None and hasattr(mem, 'association_status'):
        assoc_status = mem.association_status()
    else:
        from veil.brain.recall.recall_rotation import settings as load_rot_settings
        mem_cfg = getattr(cfg, 'memory', None) if cfg is not None else {}
        rot_base = load_rot_settings(mem_cfg)
        recall_enabled = bool((mem_cfg or {}).get('enabled', True))
        assoc_status = {
            'available': True,
            'recall_enabled': recall_enabled,
            'enabled': bool(rot_base.get('association_enabled', True)),
            'effective_mode': 'judge' if recall_enabled and rot_base.get('association_enabled', True)
                              else 'disabled',
        }
    assoc_on = bool(assoc_status.get('enabled', True))
    assoc_status = {
        **assoc_status,
        'status_text': '已启用 · 由召回判官统一选择' if assoc_on else '已关闭',
        'controls': [{
            'id': 'association',
            'name': '联想候选',
            'enabled': assoc_on,
            'tone': 'good' if assoc_on else '',
            'status_text': '已启用 · 下一轮生效' if assoc_on else '已关闭',
            'detail': '只扩展候选；是否想起及如何使用由模型判断',
            'toggle_key': 'association',
            'effective_mode': assoc_status.get('effective_mode', 'judge'),
        }],
    }
    latest_health = None
    snapshots = []
    data_root = getattr(hub, 'data_root', None) or (getattr(store, 'root', None) if store is not None else None)
    if data_root is not None and cfg is not None:
        latest_health = load_latest_report(data_root, cfg.id)
        snapshots = load_snapshots(data_root, cfg.id, limit=14)

    recall_config = None
    if cfg is not None:
        try:
            from veil.core.config_registry import recall_runtime_overview
            recall_config = recall_runtime_overview(cfg, mem)
        except Exception:
            recall_config = None

    cs = consolidation_status(hub, runs_limit=3, experience_limit=1)
    cons_summary = {key: cs[key] for key in ('available', 'error', 'settings', 'revision',
                                             'effective', 'budget', 'totals', 'policy_version')
                    if key in cs}

    return {
        'schema_version': 1,
        'source': 'brain.db',
        'counts': counts,
        'trends': {'7d': trend_7d, '30d': trend_30d},
        'layers': layers,
        'activities': activities,
        'experience': exp_status,
        'recall_judge': judge_status,
        'recall_association': assoc_status,
        'recall_config': recall_config,
        'consolidation': cons_summary,
        'health_summary': latest_health.get('summary') if latest_health else None,
        'health_scanned_at': latest_health.get('scanned_at') if latest_health else None,
        'health_snapshots': snapshots,
    }


def _format_learned_snapshot(raw):
    """Turn a learned-context JSON snapshot string into readable sectioned text for diffing."""
    if not raw:
        return ''
    if isinstance(raw, str):
        parsed = _json_load(raw, None)
    elif isinstance(raw, dict):
        parsed = raw
    else:
        parsed = None
    if not isinstance(parsed, dict):
        return str(raw)
    parts = []
    facts_text = ((parsed.get('facts') or {}).get('text') or '').strip() if isinstance(parsed.get('facts'), dict) else ''
    if facts_text:
        parts.append('[习得认知]\n' + facts_text)
    growth_text = ((parsed.get('growth') or {}).get('text') or '').strip() if isinstance(parsed.get('growth'), dict) else ''
    if growth_text:
        parts.append('[成长记录]\n' + growth_text)
    rel = parsed.get('relationship')
    rel_items = rel.get('items') if isinstance(rel, dict) else None
    if isinstance(rel_items, list) and rel_items:
        lines = [f"- ({it.get('status') or 'active'}) {it.get('text') or ''}" for it in rel_items if isinstance(it, dict)]
        if lines:
            parts.append('[关系底座]\n' + '\n'.join(lines))
    ong = parsed.get('ongoing')
    ong_items = ong.get('items') if isinstance(ong, dict) else None
    if isinstance(ong_items, list) and ong_items:
        lines = [f"- ({it.get('status') or 'active'}) {it.get('text') or ''}" for it in ong_items if isinstance(it, dict)]
        if lines:
            parts.append('[进行中事项]\n' + '\n'.join(lines))
    return '\n\n'.join(parts)


_LEARNED_TOOL_LABELS = {
    'save_facts': '更新习得认知',
    'save_growth': '更新成长记录',
    'save_relationship': '更新关系底座',
    'save_ongoing': '更新进行中事项',
    'confirm_relationship': '确认关系底座',
    'veto_relationship': '否决关系底座',
    'restore_relationship': '恢复关系底座',
    'lan_edit': '人工编辑',
}


def learned_versions(hub):
    profile = getattr(getattr(hub, 'chat', None), 'profile', None)
    raw_items = profile.read_version_history() if hasattr(profile, 'read_version_history') else []
    if not isinstance(raw_items, list):
        return []
    enriched = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        row = dict(item)
        tool = str(row.get('tool') or row.get('action') or '')
        if not row.get('reason'):
            row['reason'] = _LEARNED_TOOL_LABELS.get(tool) or (tool if tool else '自动更新')
        if not row.get('diff') and ('before' in row or 'after' in row):
            before_txt = _format_learned_snapshot(row.get('before'))
            after_txt = _format_learned_snapshot(row.get('after'))
            row['before_text'] = before_txt
            row['after_text'] = after_txt
            if before_txt != after_txt:
                row['diff'] = compute_line_diff(before_txt, after_txt)
        enriched.append(row)
    return enriched


def toggle_layer(hub, layer_id, enabled):
    """Persistently toggle a safe, controllable memory layer and read back verified state."""
    chat = getattr(hub, 'chat', None)
    cfg = getattr(chat, 'cfg', None)
    if cfg is None:
        return {'ok': False, 'error': '未找到角色配置', 'status_code': 400}

    enabled = bool(enabled)
    if layer_id in ('core', 'vector', 'cognition'):
        return {'ok': False, 'error': '该层属于核心受保护机制，不支持独立关闭', 'status_code': 400}

    try:
        if layer_id == 'experience':
            exp = getattr(chat, 'experience', None)
            if exp is None or not hasattr(exp, 'set_enabled'):
                return {'ok': False, 'error': '自动经历整理模块未就绪或不支持持久化开关', 'status_code': 503}
            exp.set_enabled(enabled)
            actual = bool(exp.status().get('enabled'))
            return {'ok': True, 'layer_id': layer_id, 'enabled': actual, 'persisted': True}

        if layer_id == 'judge':
            judge = getattr(getattr(chat, 'memory', None), 'judge', None)
            if judge is None or not hasattr(judge, 'set_enabled'):
                return {'ok': False, 'error': '想起判官模块未就绪或不支持持久化开关', 'status_code': 503}
            judge.set_enabled(enabled)
            actual = bool(judge.status().get('enabled'))
            return {'ok': True, 'layer_id': layer_id, 'enabled': actual, 'persisted': True}

        if layer_id == 'association':
            mem = getattr(chat, 'memory', None)
            if mem is None or not hasattr(mem, 'set_association_enabled'):
                return {'ok': False, 'error': '联想候选模块未就绪或不支持持久化开关', 'status_code': 503}
            status = mem.set_association_enabled(enabled)
            return {
                'ok': True, 'layer_id': layer_id, 'enabled': bool(status['enabled']),
                'effective_mode': status['effective_mode'],
                'recall_association': status, 'persisted': True,
                'persistence_path': status.get('persistence_path', ''),
            }
        return {'ok': False, 'error': f'未知的记忆层: {layer_id}', 'status_code': 404}
    except Exception as exc:
        return {'ok': False, 'error': f'切换失败: {exc}', 'status_code': 500}


def growth_analysis(hub, range_key='7d', from_date='', to_date=''):
    return growth_statistics(_brain_db_path(hub), range_key, from_date, to_date)


def day_changes(hub, date_str):
    target = (date_str or '')[:10]
    changes, maintenance_logs = memory_changes(_brain_db_path(hub), target, target)
    return {'date': target, 'changes': changes, 'maintenance_logs': maintenance_logs}


def generate_growth_report(hub, from_date='', to_date='', include_content=True, include_health=False, fmt='full'):
    """Deterministic local Markdown report for memory growth & changes (no paid LLM calls, zero silent truncation in full mode)."""
    range_key = 'custom' if (from_date and to_date) else '7d'
    data, changes = growth_report_data(_brain_db_path(hub), range_key, from_date, to_date, fmt != 'summary')
    s = data['summary']
    lines = [
        '# VEIL Brain · 记忆增长与变更报告',
        f"- 统计范围：{s['from_date']} 至 {s['to_date']}",
        f"- 生成时间：{s['last_updated_at']}",
        f"- 报告模式：{'完整开发诊断报告（无静默截断）' if fmt != 'summary' else '摘要报告'}",
        '- 生成方式：本地确定性统计（未调用付费模型，已排除凭据与敏感配置）',
        '',
        '## 1. 存量与增长统计',
        f"- 累计创建记忆：{s['total_created']} 条（当前活跃 {s['total_active']} 条，已归档 {s['total_archived']} 条，已删除 {s['total_deleted']} 条，共同经历 {s['total_events']} 个）",
        f"- 所选范围实际新增：{s['actual_added']} 条",
        f"- 所选范围修订次数：{s['actual_updated']} 次",
        f"- 所选范围归档 / 恢复 / 删除：{s['actual_archived']} / {s['actual_restored']} / {s['actual_deleted']} 条",
        f"- 所选范围活跃净增长：{s['net_growth']:+d} 条",
        f"- 事件故事：新建 {s['events_created']} 个 · 延续更新 {s['events_updated']} 次",
    ]
    if s.get('history_incomplete'):
        lines.append(f"- 历史完整性提示：{s['history_incomplete_reason']}")

    if fmt != 'summary':
        lines.extend(['', '## 2. 逐日变更明细'])
        for d in data['days']:
            if d['added'] or d['updated'] or d['archived'] or d['restored'] or d['deleted'] or d['events_created'] or d['events_updated']:
                lines.append(
                    f"- {d['date']}：新增 {d['added']} / 修订 {d['updated']} / 归档 {d['archived']} / 恢复 {d['restored']} / 删除 {d['deleted']} / "
                    f"事件新建 {d['events_created']} / 事件更新 {d['events_updated']}（净增长 {d['net_growth']:+d}）"
                )
        lines.extend(['', '## 3. 记忆与事件变更详情及技术证据'])
        changes.sort(key=lambda c: c['time'][:10])
        has_detail = bool(changes)
        for c in changes:
            lines.append(f"### [{c['kind_label']}] {c.get('title') or c.get('memory_id') or c.get('event_id')} ({c.get('time')})")
            if c.get('memory_id'):
                lines.append(f"- 记忆 ID: `{c['memory_id']}`")
            if c.get('event_id'):
                lines.append(f"- 事件 ID: `{c['event_id']}`" + (f" · 阶段 ID: `{c['stage_id']}`" if c.get('stage_id') else ''))
            lines.append(f"- 来源证据: {c.get('source') or '账本未记录'}")
            lines.append(f"- 写入/变更原因: {c['reason'] if c.get('reason') else '账本未记录具体原因'}")
            if c.get('diff'):
                lines.append(f"- 版本差异（{len(c['diff'])} 行）:")
                if include_content:
                    lines.append('```diff\n' + '\n'.join(c['diff']) + '\n```')
            if include_content:
                if c.get('old_content'):
                    lines.append(f"- 修改前内容:\n```text\n{c['old_content']}\n```")
                if c.get('content'):
                    lines.append(f"- 正文内容:\n```text\n{c['content']}\n```")
        if not has_detail:
            lines.append('- 所选时间范围内无具体记忆或事件变更记录。')

    if include_health:
        chat = getattr(hub, 'chat', None)
        cfg = getattr(chat, 'cfg', None)
        store = getattr(chat, 'store', None)
        data_root = getattr(hub, 'data_root', None) or (getattr(store, 'root', None) if store is not None else None)
        latest = load_latest_report(data_root, cfg.id) if (data_root and cfg) else None
        lines.extend(['', '## 4. 关联健康巡检摘要'])
        if latest:
            l_from = latest.get('from_date') or ''
            l_to = latest.get('to_date') or ''
            range_matched = (l_from == s['from_date'] and l_to == s['to_date'])
            hs = latest.get('summary') or {}
            warn_cnt = int(hs.get('warn_count') or 0)
            err_cnt = int(hs.get('error_count') or 0)
            incomplete = bool(latest.get('incomplete') or hs.get('incomplete'))
            if range_matched:
                lines.append(f"- 日期范围匹配：{l_from} 至 {l_to}")
            else:
                lines.append(
                    f"- 日期范围不匹配：所选范围为 {s['from_date']} 至 {s['to_date']}，"
                    f"最近一次巡检覆盖范围为 {l_from or '全部'} 至 {l_to or '最新'}（不能替代所选范围巡检）"
                )
            lines.append(
                f"- 巡检状态：{hs.get('status_label') or hs.get('status', 'unknown')} · "
                f"错误 {err_cnt} / 关注 {warn_cnt} · 巡检时间：{latest.get('scanned_at', '未知')}"
            )
            if incomplete:
                lines.append('- 缺失检查提示：该次巡检因超时未完成全部检查项，未执行项不等同通过。')
            period = latest.get('period') or {}
            if period.get('requested'):
                state = period.get('state') or period_state(period)
                if state == 'incomplete':
                    lines.append('- 指定期间检查未完成，计数未统计，不能把缺失当成 0。')
                else:
                    growth = period.get('growth') or {}
                    lines.append(
                        f"- 指定期间（{latest.get('from_date') or '最早'} 至 {latest.get('to_date') or '最新'}）："
                        f"新增记忆 {growth.get('memories_created', 0)} 条 / 事件 {growth.get('events_created', 0)} 个 / "
                        f"重复 {period.get('duplicates', {}).get('count', 0)} 组 / "
                        f"悬空引用 {period.get('dangling', {}).get('count', 0)} 处 / 索引异常 {period.get('index_anomalies', {}).get('count', 0)} 条")
                if state == 'incomplete':
                    lines.append('- 期间历史证据：本轮未完成，不判断有没有快照。')
                elif state == 'single_snapshot':
                    lines.append('- 期间历史证据：完整快照不足两条，变化未知，不写成 0。')
                elif state == 'delta':
                    lines.append('- 期间历史证据：有巡检快照可对照')
                else:
                    lines.append('- 期间历史证据：缺少该时间段的历史快照；只报告有库内时间字段支持的期间变化')
        else:
            lines.append('- 暂无健康巡检报告（尚未执行过只读巡检）。')

    return {
        'ok': True,
        'markdown': '\n'.join(lines),
        'summary': s,
    }
