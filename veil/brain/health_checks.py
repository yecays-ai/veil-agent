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


def _norm_text(text):
    return ''.join(ch for ch in (text or '').casefold() if ch.isalnum())


def _safe_title(title, memory_id):
    text = (title or '').strip()
    if not text:
        return str(memory_id)
    return text[:40] + ('…' if len(text) > 40 else '')


def _json_load(text, default):
    try:
        val = json.loads(text) if isinstance(text, str) else text
        return val if val is not None else default
    except (ValueError, TypeError):
        return default


def _exact_duplicate_groups(memories):
    sha_groups = {}
    norm_groups = {}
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
    # H-2: Exact and normalized duplicate check (deterministic, no O(N^2) cosine or <40 char heuristics).
    duplicate_groups = _exact_duplicate_groups(active_mems)
    dup_evidences = [{
        'memId': group[0]['id'],
        'label': f"{_safe_title(group[0]['title'], group[0]['id'])} 等 {len(group)} 条",
        'note': '正文内容完全一致或规范化相同',
    } for group in duplicate_groups.values()]
    h2_warn = len(dup_evidences) > 0
    checks.append({
        'id': 'H-2',
        'title': '重复记忆检查',
        'severity': 'warn' if h2_warn else 'good',
        'status_label': f"发现 {len(dup_evidences)} 组重复" if h2_warn else '未见重复记忆',
        'impact': (f"发现 {len(dup_evidences)} 组正文完全一致或规范化相同的记录（仅提示供人工查看，不自动合并删除）。"
                   if h2_warn else '当前未检测到精确或规范化重复记忆。'),
        'object': 'memories (body_sha256, body)',
        'basis': '精确哈希 + 规范化正文全量比对',
        'source': 'brain.db (mode=ro)',
        'confidence': '高可信（精确比对）',
        'evidences': dup_evidences[:20],
    })


def _check_memory_links(conn, tables, checks, active_mems, live_ids, sidecar_rows, deadline):
    # H-3: Dangling references vs genuinely unlinked records.
    # Dangling means a pointer to a missing/deleted object. Unlinked means no event, source,
    # quote, sidecar link, merge pointer or relation at all. The second kind is information,
    # not an error: it is reported with its basis and never deleted, merged or archived here.
    _guard(deadline)
    dangling_evidences = []
    sidecar_linked_ids = set()
    for r in sidecar_rows:
        mid = r['memory_id']
        if mid not in live_ids:
            continue
        links = _json_load(r['links_json'], [])
        if isinstance(links, list):
            for target in links:
                if not isinstance(target, str):
                    continue
                sidecar_linked_ids.update((mid, target))
                if target not in live_ids:
                    dangling_evidences.append({
                        'category': 'dangling', 'memId': mid,
                        'label': f"{mid} → {target}",
                        'note': 'sidecar 关联目标不存在或已删除（悬空引用，仅报告）',
                        'basis': 'sidecar_state.links_json vs memories.id',
                    })
        sources = _json_load(r['sources_json'], []) if 'sources_json' in r.keys() else []
        if isinstance(sources, list) and any(isinstance(item, str) and item.strip() for item in sources):
            sidecar_linked_ids.add(mid)
        elif isinstance(sources, dict) and sources:
            sidecar_linked_ids.add(mid)
        merged_into = r['merged_into']
        if merged_into:
            sidecar_linked_ids.add(mid)
            if merged_into in live_ids:
                sidecar_linked_ids.add(merged_into)
            if merged_into == mid or merged_into not in live_ids:
                dangling_evidences.append({
                    'category': 'dangling', 'memId': mid,
                    'label': f"{mid} (merged_into={merged_into})",
                    'note': '合并目标无效或自环（悬空引用，仅报告）',
                    'basis': 'sidecar_state.merged_into vs memories.id',
                })
    _guard(deadline)
    linked_memory_ids = set(sidecar_linked_ids)
    if 'events' in tables:
        linked_memory_ids.update(
            row[0] for row in conn.execute(
                "SELECT memory_id FROM events WHERE memory_id IS NOT NULL AND memory_id != ''"))
    if 'event_sources' in tables:
        linked_memory_ids.update(
            row[0] for row in conn.execute(
                "SELECT memory_id FROM event_sources WHERE memory_id IS NOT NULL AND memory_id != ''"))
    if 'sources' in tables:
        linked_memory_ids.update(
            row[0] for row in conn.execute(
                "SELECT memory_id FROM sources WHERE memory_id IS NOT NULL AND memory_id != ''"))
    if 'quotes' in tables:
        linked_memory_ids.update(
            row[0] for row in conn.execute(
                "SELECT memory_id FROM quotes WHERE memory_id IS NOT NULL AND memory_id != ''"))
    unlinked_memes = []
    unlinked_mem_total = 0
    unlinked_mem_truncated = False
    if ('events' in tables or 'sources' in tables or 'quotes' in tables
            or 'event_sources' in tables):
        candidates = [row for row in active_mems if row['id'] not in linked_memory_ids]
        candidates.sort(key=lambda row: row['created'] or '', reverse=True)
        unlinked_mem_total = len(candidates)
        unlinked_mem_truncated = unlinked_mem_total > 500
        for row in candidates[:ORPHAN_SAMPLE_LIMIT]:
            mid = row['id']
            unlinked_memes.append({
                'category': 'unlinked', 'memId': mid,
                'label': _safe_title(row['title'] or row['name'], mid),
                'note': (f"创建于 {row['created'] or '未知时间'}；无事件、无来源、无引述、"
                         f"无 sidecar 关联（仅提示，不代表无价值）"),
                'basis': 'memories × events/event_sources/sources/quotes/sidecar_state 反连接',
            })

    unlinked_events = []
    unlinked_event_total = 0
    unlinked_event_truncated = False
    if 'events' in tables:
        event_candidates = conn.execute(
            "SELECT event_id, title, first_at, memory_id FROM events "
            "WHERE memory_id IS NULL OR memory_id=''"
        ).fetchall()
        sourced = set()
        if 'event_sources' in tables:
            sourced.update(row[0] for row in conn.execute('SELECT event_id FROM event_sources'))
        if 'event_stages' in tables:
            sourced.update(row[0] for row in conn.execute('SELECT event_id FROM event_stages'))
        if 'event_ledger' in tables:
            sourced.update(row[0] for row in conn.execute(
                "SELECT event_id FROM event_ledger WHERE kind='stage-evidence'"))
        event_candidates = [row for row in event_candidates if row['event_id'] not in sourced]
        event_candidates.sort(key=lambda row: row['first_at'] or '', reverse=True)
        unlinked_event_total = len(event_candidates)
        unlinked_event_truncated = unlinked_event_total > 500
        for row in event_candidates[:ORPHAN_SAMPLE_LIMIT]:
            unlinked_events.append({
                'category': 'unlinked', 'eventId': row['event_id'],
                'label': _safe_title(row['title'], row['event_id']),
                'note': (f"起始 {row['first_at'] or '未知时间'}；无关联记忆、无来源、无阶段、"
                         f"无用户原话证据（仅提示，不代表无价值）"),
                'basis': 'events × event_sources/event_stages/event_ledger/memory_id 反连接',
            })

    h3_evidences = (dangling_evidences[:ORPHAN_SAMPLE_LIMIT]
                    + unlinked_memes + unlinked_events)
    h3_dangling_count = len(dangling_evidences)
    link_notes = []
    if unlinked_mem_total:
        link_notes.append(f"{unlinked_mem_total} 条活跃记忆无任何关联")
    if unlinked_event_total:
        link_notes.append(f"{unlinked_event_total} 个事件无任何关联")
    if unlinked_mem_truncated or unlinked_event_truncated:
        link_notes.append('无关联明细只列出前 15 条；计数是全量')
    checks.append({
        'id': 'H-3',
        'title': '孤立记录、悬空引用与无关联检查',
        'severity': 'warn' if dangling_evidences else 'good',
        'status_label': (f"{h3_dangling_count} 处悬空引用" if dangling_evidences
                         else ('引用完整' if not link_notes else '无悬空引用；存在无关联记录（仅提示）')),
        'impact': ((f"发现 {h3_dangling_count} 处悬空引用（指向不存在/已删除对象）；"
                    if dangling_evidences else '未发现悬空引用；')
                   + ('；'.join(link_notes) + '。' if link_notes else '所有可解析引用均指向有效对象。')
                   + ' 无关联只表示当前没有可追溯连接，不等于无价值；本检查只报告，不自动删除、合并或归档。'),
        'object': ('sidecar_state.links_json/merged_into、events.memory_id；'
                   'memories × events/sources/quotes/sidecar_state'),
        'basis': ('悬空引用=精确外键核验；无关联=反连接核验（不看正文质量，不做价值判断）'
                  + ('；事件取样上限 500' if unlinked_event_truncated else '')),
        'source': 'brain.db (mode=ro)',
        'confidence': '高可信（精确引用/反连接核验）；无关联为提示级',
        'evidences': h3_evidences,
        'scope': 'current',
        'counts': {'dangling': h3_dangling_count,
                   'unlinked_memories': unlinked_mem_total,
                   'unlinked_events': unlinked_event_total},
    })

    return dangling_evidences


def _check_events(conn, tables, checks, live_ids, event_rows, event_total, events_sampled, deadline):
    # H-4: Event source broken links
    _guard(deadline)
    ev_link_issues = []
    for i, ev in enumerate(event_rows):
        if i % 500 == 0:
            _guard(deadline)
        mid = ev['memory_id']
        if mid and mid not in live_ids:
            ev_link_issues.append({
                'eventId': ev['event_id'],
                'label': _safe_title(ev['title'], ev['event_id']),
                'note': f"关联记忆 {mid} 不在有效记忆库中",
            })
    stage_ev_total = conn.execute(
        "SELECT COUNT(*) FROM event_ledger WHERE kind='stage-evidence'").fetchone()[0] if 'event_ledger' in tables else 0
    _guard(deadline)
    stage_ev_rows = conn.execute(
        "SELECT event_id, payload_json FROM event_ledger WHERE kind='stage-evidence' LIMIT ?",
        (STAGE_EVIDENCE_LIMIT,)).fetchall() if 'event_ledger' in tables else []
    chat_ev_count = 0
    for sr in stage_ev_rows:
        payload = _json_load(sr['payload_json'], {})
        if payload.get('kind') == 'chat':
            chat_ev_count += 1
    checks.append({
        'id': 'H-4',
        'title': '事件来源与记忆链接完整性',
        'severity': 'warn' if (ev_link_issues or events_sampled) else 'good',
        'status_label': (f"已核验 {len(event_rows)}/{event_total} 个事件（未全量）" if events_sampled
                         else (f"{len(ev_link_issues)} 条事件链接断开" if ev_link_issues else '事件关联完整')),
        'impact': (f"发现 {len(ev_link_issues)} 个事件的 memory_id 指向已失效记忆；stage-evidence 共 {stage_ev_total} 条（其中 chat 原话证据 {chat_ev_count} 条）。"
                   if ev_link_issues else (f"已核验 {len(event_rows)}/{event_total} 个事件的链接，剩余事件未在本轮时限内检查；stage-evidence 共 {stage_ev_total} 条（chat 证据 {chat_ev_count} 条）。"
                                       if events_sampled else f"全部 {event_total} 个事件链接正常；stage-evidence 共 {stage_ev_total} 条（chat 证据 {chat_ev_count} 条）。")),
        'object': 'events.memory_id / event_ledger(stage-evidence)',
        'basis': '精确引用集合核对',
        'source': 'brain.db (mode=ro)',
        'confidence': '高可信（精确引用核验）',
        'evidences': ev_link_issues[:15],
    })

    # H-5: Event timeline anomalies
    _guard(deadline)
    ev_time_issues = []
    for i, ev in enumerate(event_rows):
        if i % 500 == 0:
            _guard(deadline)
        eid = ev['event_id']
        fa = _parse_dt(ev['first_at'])
        la = _parse_dt(ev['last_at'])
        if fa and la and fa > la:
            ev_time_issues.append({'eventId': eid, 'label': _safe_title(ev['title'], eid), 'note': '事件起止时间逆序 (first_at > last_at)'})
        payload = _json_load(ev['payload_json'], {})
        if payload.get('story_pending') or payload.get('dirty'):
            ev_time_issues.append({'eventId': eid, 'label': _safe_title(ev['title'], eid), 'note': '故事待重整或投影脏标记'})
        if payload.get('pending_review'):
            ev_time_issues.append({'eventId': eid, 'label': _safe_title(ev['title'], eid), 'note': '有待人工审核的冲突更新草稿'})
    checks.append({
        'id': 'H-5',
        'title': '事件时间线与待重整状态',
        'severity': 'warn' if (ev_time_issues or events_sampled) else 'good',
        'status_label': (f"已核验 {len(event_rows)}/{event_total} 个事件（未全量）" if events_sampled
                         else (f"{len(ev_time_issues)} 项待重整或时间异常" if ev_time_issues else '时间线有序')),
        'impact': (f"共有 {len(ev_time_issues)} 个事件存在待重整、待复核草稿或时间顺序提示。"
                   if ev_time_issues else (f"已核验 {len(event_rows)}/{event_total} 个事件的时间线，剩余事件未在本轮时限内检查。"
                                       if events_sampled else '所有事件时间线顺序与状态标记正常。')),
        'object': 'events(first_at, last_at, payload_json) / event_stages',
        'basis': '确定性时间边界与待处理标志位核对',
        'source': 'brain.db (mode=ro)',
        'confidence': '高可信（确定性校验）',
        'evidences': ev_time_issues[:15],
    })

    return ev_link_issues


def _check_distribution(checks, live_mems, stats):
    # H-1: Memory growth & distribution
    by_bucket = {}
    total_chars = 0
    for r in live_mems:
        b = r['bucket'] or 'unknown'
        by_bucket[b] = by_bucket.get(b, 0) + 1
        total_chars += len(r['body'] or '')
    checks.append({
        'id': 'H-1',
        'title': '记忆增长与各层数据分布',
        'severity': 'good',
        'status_label': '分布正常',
        'impact': f"活跃记忆 {stats['active_memories']} 条（置顶 {stats['pinned_memories']} 条），已归档 {stats['archived_memories']} 条，事件故事 {stats['events_total']} 段，累计正文 {total_chars:,} 字。",
        'object': 'memories / events / versions / learned-context',
        'basis': f"分桶分布：{', '.join(f'{k}={v}' for k, v in sorted(by_bucket.items())) or '无'}",
        'source': 'brain.db (mode=ro)',
        'confidence': '高可信（精确 SQLite 统计）',
        'evidences': [],
    })


def _check_integrity(conn, checks, live_mems, empty_versions, deadline):
    # H-6: Data integrity & versions
    _guard(deadline)
    integrity_issues = []
    try:
        qc = conn.execute('PRAGMA quick_check').fetchone()
        if not qc or qc[0] != 'ok':
            integrity_issues.append({'label': 'SQLite quick_check', 'note': str(qc[0] if qc else 'failed')})
    except sqlite3.Error as exc:
        integrity_issues.append({'label': 'SQLite quick_check', 'note': str(exc)})

    crlf_count = 0
    sha_mismatch = []
    for i, r in enumerate(live_mems):
        if i % 500 == 0:
            _guard(deadline)
        if r['has_crlf']:
            crlf_count += 1
        calc = hashlib.sha256((r['body'] or '').encode('utf-8')).hexdigest()
        if r['body_sha256'] and calc != r['body_sha256']:
            sha_mismatch.append({'memId': r['id'], 'label': _safe_title(r['title'], r['id']), 'note': 'body_sha256 与正文实际哈希不一致'})

    all_h6 = integrity_issues + sha_mismatch
    h6_warn = bool(all_h6 or empty_versions > 0)
    checks.append({
        'id': 'H-6',
        'title': '数据库完整性与版本账本校验',
        'severity': 'warn' if h6_warn else 'good',
        'status_label': '发现校验异常' if h6_warn else (f"{crlf_count} 条含 CRLF 换行" if crlf_count else '完整性良好'),
        'impact': (f"PRAGMA quick_check 与版本核验发现 {len(all_h6)} 项异常，{empty_versions} 条空版本；另有 {crlf_count} 条卡片使用 CRLF 换行（已知历史格式特征）。"
                   if (h6_warn or crlf_count) else 'SQLite quick_check 通过，正文哈希与版本记录全部一致。'),
        'object': 'PRAGMA quick_check / body_sha256 / versions / raw_markdown',
        'basis': f"SQLite quick_check + UTF-8 SHA-256 + CRLF 统计 ({crlf_count} 条)",
        'source': 'brain.db (mode=ro)',
        'confidence': '高可信（确定性密码学/结构校验）',
        'evidences': all_h6[:15],
    })


def _vector_dimension(row):
    try:
        return int(row['dim'] or 0)
    except (TypeError, ValueError):
        return 0


def _memory_vector_issues(r, vr, vector_identity):
    dominant_dim = vector_identity['dominant_dim']
    stored_embedding_model = vector_identity['stored_model']
    vec_issues = []
    mid = r['id']
    vstate = r['vector_state'] or 'ready'
    if vstate != 'ready':
        vec_issues.append({'memId': mid, 'label': _safe_title(r['title'], mid),
                           'note': f"vector_state={vstate}（关键词检索可用）",
                           'basis': 'memories.vector_state'})
    elif vr is None:
        vec_issues.append({'memId': mid, 'label': _safe_title(r['title'], mid),
                           'note': '状态为 ready 但缺少向量行',
                           'basis': 'memories vs vectors 外键'})
    else:
        dim = _vector_dimension(vr)
        if dim <= 0:
            vec_issues.append({'memId': mid, 'label': _safe_title(r['title'], mid),
                               'note': f"向量记录维度无效：{dim}",
                               'basis': 'vectors.dim'})
        elif dominant_dim and dim != dominant_dim:
            vec_issues.append({
                'memId': mid, 'label': _safe_title(r['title'], mid),
                'note': (f"向量维度 {dim} 与库内主导维度 {dominant_dim} 不一致"
                         f"（可能是换模型后尚未重建，不按固定 1024 维判断）"),
                'basis': 'vectors.dim vs 库内维度分布',
            })
        elif vr['bytes'] is not None and vr['bytes'] != dim * 4:
            vec_issues.append({'memId': mid, 'label': _safe_title(r['title'], mid),
                               'note': f"向量字节数 {vr['bytes']} 与记录维度 {dim} 不符",
                               'basis': 'length(vector) vs vectors.dim × 4'})
        if vr['content_hash'] and r['body_sha256'] and vr['content_hash'] != r['body_sha256']:
            is_legacy_hash = not stored_embedding_model
            vec_issues.append({
                'memId': mid, 'label': _safe_title(r['title'], mid),
                'note': ('历史迁移向量哈希口径与当前 body_sha256 不同（不代表向量损坏，是否重建需确认）'
                         if is_legacy_hash else '正文修改后向量 content_hash 未同步'),
                'basis': 'vectors.content_hash vs memories.body_sha256',
            })
    return vec_issues


def _check_retrieval_index(conn, tables, checks, active_mems, live_ids, vector_rows,
                           configured_embedding_model, deadline):
    # Vector identity: never assume a dimension. `meta.embedding_model` is what the writer
    # recorded; the configured model comes from the live role settings. Dimensions are
    # reported as stored, and a dimension only counts as unexpected relative to the rest of
    # this database (or the configured model identity), not against a constant.
    stored_embedding_model = ''
    if 'meta' in tables:
        try:
            meta_row = conn.execute(
                'SELECT value FROM meta WHERE key=?', ('embedding_model',)).fetchone()
            stored_embedding_model = str((meta_row[0] if meta_row else '') or '').strip()
        except sqlite3.Error:
            stored_embedding_model = ''
    configured_model = str(configured_embedding_model or '').strip()
    dim_counts = Counter(_vector_dimension(row) for row in vector_rows)
    dominant_dim = max(dim_counts, key=lambda dim: (dim_counts[dim], dim), default=0)
    vector_identity = {
        'configured_model': configured_model,
        'stored_model': stored_embedding_model,
        'model_mismatch': bool(configured_model and stored_embedding_model
                               and configured_model != stored_embedding_model),
        'model_recorded': bool(stored_embedding_model),
        'dimensions': {str(dim): count for dim, count in sorted(dim_counts.items())},
        'dominant_dim': dominant_dim,
        'mixed_dimensions': sum(dim > 0 for dim in dim_counts) > 1,
    }
    # H-7: Retrieval index consistency, relative to the stored/configured embedding identity.
    _guard(deadline)
    vec_by_id = {vr['memory_id']: vr for vr in vector_rows}
    vec_issues = []
    if vector_identity['model_mismatch']:
        vec_issues.append({
            'label': 'Embedding 模型身份不一致',
            'note': (f"Embedding 模型身份不一致：角色配置为 {configured_model}，"
                     f"库内记录为 {stored_embedding_model}；"
                     f"旧向量不可与当前查询向量混用，需显式重建索引"),
            'basis': 'cfg.memory.model vs meta.embedding_model',
        })
    elif configured_model and not stored_embedding_model:
        vec_issues.append({
            'label': '库内未记录 Embedding 模型身份',
            'note': (f"角色配置为 {configured_model}，但 meta.embedding_model 为空；"
                     f"无法据此判断现存向量属于哪个模型"),
            'basis': 'meta.embedding_model 缺失',
        })
    if vector_identity['mixed_dimensions']:
        vec_issues.append({
            'label': '库内向量维度不统一',
            'note': ('已存维度分布：' + ', '.join(
                f"{dim}维×{count}" for dim, count in sorted(dim_counts.items())) +
                f"；主导维度 {dominant_dim} 维（未假定固定维度）"),
            'basis': 'vectors.dim GROUP BY',
        })
    issues_by_id = {}
    for i, r in enumerate(active_mems):
        if i % 500 == 0:
            _guard(deadline)
        issues = _memory_vector_issues(r, vec_by_id.get(r['id']), vector_identity)
        issues_by_id[r['id']] = issues
        vec_issues.extend(issues)
    residual_tomb_vecs = [vr['memory_id'] for vr in vector_rows if vr['memory_id'] not in live_ids]
    for tid in residual_tomb_vecs[:10]:
        vec_issues.append({'label': f"残留向量 {tid}", 'note': '对应记忆已删除或成为墓碑',
                           'basis': 'vectors vs memories 活跃集合'})
    parts = []
    if stored_embedding_model or configured_model:
        parts.append(f"Embedding 模型：库内 {stored_embedding_model or '未记录'}"
                     f" / 配置 {configured_model or '未配置'}")
    if dim_counts:
        parts.append('维度分布：' + ', '.join(
            f"{dim}维×{count}" for dim, count in sorted(dim_counts.items())))
    checks.append({
        'id': 'H-7',
        'title': '检索索引与记忆数据一致性',
        'severity': 'warn' if vec_issues else 'good',
        'status_label': f"{len(vec_issues)} 条索引待同步" if vec_issues else '索引一致',
        'impact': ((f"发现 {len(vec_issues)} 项向量索引待补齐、维度/模型不一致、哈希滞后或墓碑残留"
                    f"（仅提示，不自动重算付费向量）。" if vec_issues else
                    f"全部 {len(active_mems)} 条活跃记忆向量维度自洽、模型身份一致、内容哈希一致，"
                    f"无墓碑残留。")
                   + (' ' + '；'.join(parts) + '。' if parts else '')),
        'object': 'memories(vector_state, body_sha256) vs vectors(dim, content_hash, length) / meta.embedding_model',
        'basis': '逐条外键、哈希与长度对账；维度以库内分布和记录值为准，不使用固定维度',
        'source': 'brain.db (mode=ro)',
        'confidence': '高可信（确定性对账）',
        'evidences': vec_issues[:20],
        'vector_identity': vector_identity,
    })
    return vec_by_id, vector_identity, issues_by_id
