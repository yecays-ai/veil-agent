"""Read-only checks of Brain records, links, events and retrieval integrity."""
import hashlib
import json
import sqlite3
import time
from collections import Counter

from veil.brain.storage.brain_read import record_wall_time as _parse_dt

ORPHAN_SAMPLE_LIMIT = 15
STAGE_EVIDENCE_LIMIT = 20000


class _ScanTimeout(Exception):
    """Raised internally when the whole scan has used up its time budget."""


def _deadline_reached(deadline):
    return time.monotonic() >= deadline


def _guard(deadline):
    if _deadline_reached(deadline):
        raise _ScanTimeout


def _check(checks, cid, title, severity, status_label, impact, *, obj, basis, confidence,
           source='brain.db (mode=ro)', evidences=(), **extra):
    row = {'id': cid, 'title': title, 'severity': severity, 'status_label': status_label,
           'impact': impact, 'object': obj, 'basis': basis, 'source': source,
           'confidence': confidence, 'evidences': list(evidences)}
    row.update(extra)
    checks.append(row)
    return row


def _norm_text(text):
    return ''.join(ch for ch in (text or '').casefold() if ch.isalnum())


def _safe_title(title, memory_id):
    text = (title or '').strip()
    return (text[:40] + ('…' if len(text) > 40 else '')) if text else str(memory_id)


def _json_load(text, default):
    try:
        value = json.loads(text) if isinstance(text, str) else text
        return value if value is not None else default
    except (ValueError, TypeError):
        return default


def _exact_duplicate_groups(memories):
    sha_groups, norm_groups = {}, {}
    for record in memories:
        body = record['body'] or ''
        sha = record['body_sha256'] or hashlib.sha256(body.encode('utf-8')).hexdigest()
        sha_groups.setdefault(sha, []).append(record)
        norm = _norm_text(body)
        if len(norm) >= 12:
            norm_groups.setdefault(norm, []).append(record)
    groups = {}
    for group in (*sha_groups.values(), *norm_groups.values()):
        if len(group) > 1:
            groups.setdefault(tuple(sorted(record['id'] for record in group)), group)
    return groups


def _check_duplicates(checks, active_mems):
    groups = list(_exact_duplicate_groups(active_mems).values())
    evidences = [{'memId': g[0]['id'], 'label': f"{_safe_title(g[0]['title'], g[0]['id'])} 等 {len(g)} 条",
                  'note': '正文内容完全一致或规范化相同'} for g in groups]
    _check(checks, 'H-2', '重复记忆检查', 'warn' if evidences else 'good',
           f"发现 {len(evidences)} 组重复" if evidences else '未见重复记忆',
           f"发现 {len(evidences)} 组正文完全一致或规范化相同的记录（仅提示供人工查看，不自动合并删除）。"
           if evidences else '当前未检测到精确或规范化重复记忆。',
           obj='memories (body_sha256, body)', basis='精确哈希 + 规范化正文全量比对',
           confidence='高可信（精确比对）', evidences=evidences[:20])


def _check_memory_links(conn, tables, checks, active_mems, live_ids, sidecar_rows, deadline):
    _guard(deadline)
    dangling_evidences = []
    linked_memory_ids = set()
    for r in sidecar_rows:
        mid = r['memory_id']
        if mid not in live_ids:
            continue
        links = _json_load(r['links_json'], [])
        if isinstance(links, list):
            for target in links:
                if not isinstance(target, str):
                    continue
                linked_memory_ids.update((mid, target))
                if target not in live_ids:
                    dangling_evidences.append({
                        'category': 'dangling', 'memId': mid, 'label': f"{mid} → {target}",
                        'note': 'sidecar 关联目标不存在或已删除（悬空引用，仅报告）',
                        'basis': 'relations.target_id (legacy: sidecar_state.links_json) vs memories.id'})
        sources = _json_load(r['sources_json'], []) if 'sources_json' in r.keys() else []
        if ((isinstance(sources, list) and any(isinstance(item, str) and item.strip() for item in sources))
                or (isinstance(sources, dict) and sources)):
            linked_memory_ids.add(mid)
        merged_into = r['merged_into']
        if merged_into:
            linked_memory_ids.add(mid)
            if merged_into in live_ids:
                linked_memory_ids.add(merged_into)
            if merged_into == mid or merged_into not in live_ids:
                dangling_evidences.append({
                    'category': 'dangling', 'memId': mid, 'label': f"{mid} (merged_into={merged_into})",
                    'note': '合并目标无效或自环（悬空引用，仅报告）',
                    'basis': 'sidecar_state.merged_into vs memories.id'})
    _guard(deadline)
    link_tables = tables.intersection(('events', 'event_sources', 'sources', 'quotes'))
    unlinked_memes = []
    unlinked_mem_total = 0
    if link_tables:
        for table in link_tables:
            linked_memory_ids.update(row[0] for row in conn.execute(
                f"SELECT memory_id FROM {table} WHERE memory_id IS NOT NULL AND memory_id != ''"))
        candidates = [row for row in active_mems if row['id'] not in linked_memory_ids]
        candidates.sort(key=lambda row: row['created'] or '', reverse=True)
        unlinked_mem_total = len(candidates)
        for row in candidates[:ORPHAN_SAMPLE_LIMIT]:
            mid = row['id']
            unlinked_memes.append({
                'category': 'unlinked', 'memId': mid, 'label': _safe_title(row['title'] or row['name'], mid),
                'note': f"创建于 {row['created'] or '未知时间'}；无事件、无来源、无引述、无 sidecar 关联（仅提示，不代表无价值）",
                'basis': 'memories × events/event_sources/sources/quotes/sidecar_state 反连接'})
    unlinked_events = []
    unlinked_event_total = 0
    if 'events' in tables:
        sources = [f'SELECT event_id FROM {table}' for table in ('event_sources', 'event_stages') if table in tables]
        if 'event_ledger' in tables:
            if 'event_stages' in tables:
                from veil.brain.storage.brain_events import STAGE_EVIDENCE
                sources.append(f'SELECT event_id FROM {STAGE_EVIDENCE}')
            else:
                sources.append("SELECT event_id FROM event_ledger WHERE kind='stage-evidence'")
        query = "SELECT event_id, title, first_at, COUNT(*) OVER () AS total FROM events WHERE (memory_id IS NULL OR memory_id='')"
        if sources:
            query += " AND event_id NOT IN (SELECT event_id FROM (" + " UNION ALL ".join(sources) + ") WHERE event_id IS NOT NULL)"
        for row in conn.execute(query + " ORDER BY first_at DESC LIMIT ?", (ORPHAN_SAMPLE_LIMIT,)):
            unlinked_event_total = row['total']
            unlinked_events.append({
                'category': 'unlinked', 'eventId': row['event_id'],
                'label': _safe_title(row['title'], row['event_id']),
                'note': f"起始 {row['first_at'] or '未知时间'}；无关联记忆、无来源、无阶段、无用户原话证据（仅提示，不代表无价值）",
                'basis': 'events × event_sources/event_stages/event_ledger/memory_id 反连接'})
    notes = []
    if unlinked_mem_total:
        notes.append(f"{unlinked_mem_total} 条活跃记忆无任何关联")
    if unlinked_event_total:
        notes.append(f"{unlinked_event_total} 个事件无任何关联")
    if max(unlinked_mem_total, unlinked_event_total) > ORPHAN_SAMPLE_LIMIT:
        notes.append(f'无关联明细每类只列出前 {ORPHAN_SAMPLE_LIMIT} 条；计数是全量')
    _check(checks, 'H-3', '孤立记录、悬空引用与无关联检查',
           'warn' if dangling_evidences else 'good',
           (f"{len(dangling_evidences)} 处悬空引用" if dangling_evidences
            else ('引用完整' if not notes else '无悬空引用；存在无关联记录（仅提示）')),
           ((f"发现 {len(dangling_evidences)} 处悬空引用（指向不存在/已删除对象）；"
             if dangling_evidences else '未发现悬空引用；')
            + ('；'.join(notes) + '。' if notes else '所有可解析引用均指向有效对象。')
            + ' 无关联只表示当前没有可追溯连接，不等于无价值；本检查只报告，不自动删除、合并或归档。'),
           obj='relations.target_id、sidecar_state.merged_into、events.memory_id；memories × events/sources/quotes/sidecar_state',
           basis='悬空引用=精确外键核验；无关联=反连接核验（不看正文质量，不做价值判断）',
           confidence='高可信（精确引用/反连接核验）；无关联为提示级',
           evidences=dangling_evidences[:ORPHAN_SAMPLE_LIMIT] + unlinked_memes + unlinked_events,
           scope='current',
           counts={'dangling': len(dangling_evidences), 'unlinked_memories': unlinked_mem_total,
                   'unlinked_events': unlinked_event_total})
    return dangling_evidences


def _check_events(conn, tables, checks, live_ids, event_rows, event_total, events_sampled, deadline, *, archived_ids=()):
    _guard(deadline)
    ev_link_issues, ev_time_issues = [], []
    archived_rebuilds = 0
    for i, ev in enumerate(event_rows):
        if i % 500 == 0:
            _guard(deadline)
        eid, title = ev['event_id'], _safe_title(ev['title'], ev['event_id'])
        mid = ev['memory_id']
        if mid and mid not in live_ids:
            ev_link_issues.append({'eventId': eid, 'label': title, 'note': f"关联记忆 {mid} 不在有效记忆库中"})
    stage_total = conn.execute(
        "SELECT COUNT(*) FROM event_ledger WHERE kind='stage-evidence'").fetchone()[0] if 'event_ledger' in tables else 0
    _guard(deadline)
    stage_rows = conn.execute(
        "SELECT payload_json FROM event_ledger WHERE kind='stage-evidence' LIMIT ?",
        (STAGE_EVIDENCE_LIMIT,)).fetchall() if 'event_ledger' in tables else []
    chat_count = sum(1 for row in stage_rows if _json_load(row['payload_json'], {}).get('kind') == 'chat')
    checked = f"{len(event_rows)}/{event_total}"
    _check(checks, 'H-4', '事件来源与记忆链接完整性',
           'warn' if (ev_link_issues or events_sampled) else 'good',
           (f"已核验 {checked} 个事件（未全量）" if events_sampled
            else (f"{len(ev_link_issues)} 条事件链接断开" if ev_link_issues else '事件关联完整')),
           (f"发现 {len(ev_link_issues)} 个事件的 memory_id 指向已失效记忆；stage-evidence 共 {stage_total} 条（其中 chat 原话证据 {chat_count} 条）。"
            if ev_link_issues else
            (f"已核验 {checked} 个事件的链接，剩余事件未在本轮时限内检查" if events_sampled else f"全部 {event_total} 个事件链接正常")
            + f"；stage-evidence 共 {stage_total} 条（chat 证据 {chat_count} 条）。"),
           obj='events.memory_id / event_ledger(stage-evidence)', basis='精确引用集合核对',
           confidence='高可信（精确引用核验）', evidences=ev_link_issues[:15])
    _guard(deadline)
    for i, ev in enumerate(event_rows):
        if i % 500 == 0:
            _guard(deadline)
        eid, title = ev['event_id'], _safe_title(ev['title'], ev['event_id'])
        fa, la = _parse_dt(ev['first_at']), _parse_dt(ev['last_at'])
        if fa and la and fa > la:
            ev_time_issues.append({'eventId': eid, 'label': title, 'note': '事件起止时间逆序 (first_at > last_at)'})
        payload = _json_load(ev['payload_json'], {})
        if (payload.get('story_pending') or payload.get('dirty')) and ev['memory_id'] in archived_ids:
            archived_rebuilds += 1
        elif payload.get('story_pending') or payload.get('dirty'):
            ev_time_issues.append({'eventId': eid, 'label': title, 'note': '故事待重整或投影脏标记'})
        if payload.get('pending_review'):
            ev_time_issues.append({'eventId': eid, 'label': title, 'note': '有待人工审核的冲突更新草稿'})
    _check(checks, 'H-5', '事件时间线与待重整状态',
           'warn' if (ev_time_issues or events_sampled) else 'good',
           (f"已核验 {checked} 个事件（未全量）" if events_sampled
            else (f"{len(ev_time_issues)} 项待重整或时间异常" if ev_time_issues else '时间线有序')),
           (f"共有 {len(ev_time_issues)} 个事件存在待重整、待复核草稿或时间顺序提示。"
            if ev_time_issues else
            (f"已核验 {checked} 个事件的时间线，剩余事件未在本轮时限内检查。"
             if events_sampled else '所有事件时间线顺序与状态标记正常。'))
           + (f' {archived_rebuilds} 个归档事件保留重整标记，恢复活跃后再处理。' if archived_rebuilds else ''),
           obj='events(first_at, last_at, payload_json) / event_stages',
           basis='确定性时间边界与待处理标志位核对', confidence='高可信（确定性校验）',
           evidences=ev_time_issues[:15])
    return ev_link_issues


def _check_distribution(checks, live_mems, stats):
    by_bucket, total_chars = {}, 0
    for r in live_mems:
        bucket = r['bucket'] or 'unknown'
        by_bucket[bucket] = by_bucket.get(bucket, 0) + 1
        total_chars += len(r['body'] or '')
    _check(checks, 'H-1', '记忆增长与各层数据分布', 'good', '分布正常',
           f"活跃记忆 {stats['active_memories']} 条（置顶 {stats['pinned_memories']} 条），已归档 {stats['archived_memories']} 条，"
           f"事件故事 {stats['events_total']} 段，累计正文 {total_chars:,} 字。",
           obj='memories / events / versions / learned-context',
           basis=f"分桶分布：{', '.join(f'{k}={v}' for k, v in sorted(by_bucket.items())) or '无'}",
           confidence='高可信（精确 SQLite 统计）')


def _check_integrity(conn, checks, live_mems, empty_versions, deadline):
    _guard(deadline)
    issues = []
    try:
        qc = conn.execute('PRAGMA quick_check').fetchone()
        if not qc or qc[0] != 'ok':
            issues.append({'label': 'SQLite quick_check', 'note': str(qc[0] if qc else 'failed')})
    except sqlite3.Error as exc:
        issues.append({'label': 'SQLite quick_check', 'note': str(exc)})
    crlf_count = 0
    for i, r in enumerate(live_mems):
        if i % 500 == 0:
            _guard(deadline)
        crlf_count += bool(r['has_crlf'])
        calc = hashlib.sha256((r['body'] or '').encode('utf-8')).hexdigest()
        if r['body_sha256'] and calc != r['body_sha256']:
            issues.append({'memId': r['id'], 'label': _safe_title(r['title'], r['id']),
                           'note': 'body_sha256 与正文实际哈希不一致'})
    warn = bool(issues or empty_versions > 0)
    _check(checks, 'H-6', '数据库完整性与版本账本校验', 'warn' if warn else 'good',
           '发现校验异常' if warn else (f"{crlf_count} 条含 CRLF 换行" if crlf_count else '完整性良好'),
           (f"PRAGMA quick_check 与版本核验发现 {len(issues)} 项异常，{empty_versions} 条空版本；另有 {crlf_count} 条卡片使用 CRLF 换行（已知历史格式特征）。"
            if (warn or crlf_count) else 'SQLite quick_check 通过，正文哈希与版本记录全部一致。'),
           obj='PRAGMA quick_check / body_sha256 / versions / raw_markdown',
           basis=f"SQLite quick_check + UTF-8 SHA-256 + CRLF 统计 ({crlf_count} 条)",
           confidence='高可信（确定性密码学/结构校验）', evidences=issues[:15])


def _vector_dimension(row):
    try:
        return int(row['dim'] or 0)
    except (TypeError, ValueError):
        return 0


def _memory_vector_issues(r, vr, vector_identity):
    vec_issues, mid = [], r['id']

    def issue(note, basis):
        return {'memId': mid, 'label': _safe_title(r['title'], mid), 'note': note, 'basis': basis}

    vstate = r['vector_state'] or 'ready'
    if vstate != 'ready':
        vec_issues.append(issue(f"vector_state={vstate}（关键词检索可用）", 'memories.vector_state'))
    elif vr is None:
        vec_issues.append(issue('状态为 ready 但缺少向量行', 'memories vs vectors 外键'))
    else:
        dim = _vector_dimension(vr)
        if dim <= 0:
            vec_issues.append(issue(f"向量记录维度无效：{dim}", 'vectors.dim'))
        elif vector_identity['dominant_dim'] and dim != vector_identity['dominant_dim']:
            vec_issues.append(issue(
                f"向量维度 {dim} 与库内主导维度 {vector_identity['dominant_dim']} 不一致（可能是换模型后尚未重建，不按固定 1024 维判断）",
                'vectors.dim vs 库内维度分布'))
        elif vr['bytes'] is not None and vr['bytes'] != dim * 4:
            vec_issues.append(issue(f"向量字节数 {vr['bytes']} 与记录维度 {dim} 不符",
                                    'length(vector) vs vectors.dim × 4'))
        if vr['content_hash'] and r['body_sha256'] and vr['content_hash'] != r['body_sha256']:
            vec_issues.append(issue(
                '历史迁移向量哈希口径与当前 body_sha256 不同（不代表向量损坏，是否重建需确认）'
                if not vector_identity['stored_model'] else '正文修改后向量 content_hash 未同步',
                'vectors.content_hash vs memories.body_sha256'))
    return vec_issues


def _check_retrieval_index(conn, tables, checks, active_mems, live_ids, vector_rows,
                           configured_embedding_model, deadline):
    stored_model = ''
    if 'meta' in tables:
        try:
            row = conn.execute('SELECT value FROM meta WHERE key=?', ('embedding_model',)).fetchone()
            stored_model = str((row[0] if row else '') or '').strip()
        except sqlite3.Error:
            stored_model = ''
    configured_model = str(configured_embedding_model or '').strip()
    dim_counts = Counter(_vector_dimension(row) for row in vector_rows)
    dominant_dim = max(dim_counts, key=lambda dim: (dim_counts[dim], dim), default=0)
    identity = {
        'configured_model': configured_model, 'stored_model': stored_model,
        'model_mismatch': bool(configured_model and stored_model and configured_model != stored_model),
        'model_recorded': bool(stored_model),
        'dimensions': {str(dim): count for dim, count in sorted(dim_counts.items())},
        'dominant_dim': dominant_dim,
        'mixed_dimensions': sum(dim > 0 for dim in dim_counts) > 1,
    }
    _guard(deadline)
    vec_by_id = {vr['memory_id']: vr for vr in vector_rows}
    vec_issues = []
    if identity['model_mismatch']:
        vec_issues.append({'label': 'Embedding 模型身份不一致',
                           'note': f"Embedding 模型身份不一致：角色配置为 {configured_model}，库内记录为 {stored_model}；旧向量不可与当前查询向量混用，需显式重建索引",
                           'basis': 'cfg.memory.model vs meta.embedding_model'})
    elif configured_model and not stored_model:
        vec_issues.append({'label': '库内未记录 Embedding 模型身份',
                           'note': f"角色配置为 {configured_model}，但 meta.embedding_model 为空；无法据此判断现存向量属于哪个模型",
                           'basis': 'meta.embedding_model 缺失'})
    distribution = ', '.join(f"{dim}维×{count}" for dim, count in sorted(dim_counts.items()))
    if identity['mixed_dimensions']:
        vec_issues.append({'label': '库内向量维度不统一',
                           'note': f"已存维度分布：{distribution}；主导维度 {dominant_dim} 维（未假定固定维度）",
                           'basis': 'vectors.dim GROUP BY'})
    issues_by_id = {}
    for i, r in enumerate(active_mems):
        if i % 500 == 0:
            _guard(deadline)
        issues_by_id[r['id']] = _memory_vector_issues(r, vec_by_id.get(r['id']), identity)
        vec_issues.extend(issues_by_id[r['id']])
    for tid in [vr['memory_id'] for vr in vector_rows if vr['memory_id'] not in live_ids][:10]:
        vec_issues.append({'label': f"残留向量 {tid}", 'note': '对应记忆已删除或成为墓碑',
                           'basis': 'vectors vs memories 活跃集合'})
    parts = []
    if stored_model or configured_model:
        parts.append(f"Embedding 模型：库内 {stored_model or '未记录'} / 配置 {configured_model or '未配置'}")
    if dim_counts:
        parts.append('维度分布：' + distribution)
    _check(checks, 'H-7', '检索索引与记忆数据一致性', 'warn' if vec_issues else 'good',
           f"{len(vec_issues)} 条索引待同步" if vec_issues else '索引一致',
           (f"发现 {len(vec_issues)} 项向量索引待补齐、维度/模型不一致、哈希滞后或墓碑残留（仅提示，不自动重算付费向量）。"
            if vec_issues else
            f"全部 {len(active_mems)} 条活跃记忆向量维度自洽、模型身份一致、内容哈希一致，无墓碑残留。")
           + (' ' + '；'.join(parts) + '。' if parts else ''),
           obj='memories(vector_state, body_sha256) vs vectors(dim, content_hash, length) / meta.embedding_model',
           basis='逐条外键、哈希与长度对账；维度以库内分布和记录值为准，不使用固定维度',
           confidence='高可信（确定性对账）', evidences=vec_issues[:20], vector_identity=identity)
    return vec_by_id, identity, issues_by_id
