"""Read-only checks of Brain records, links, events and retrieval integrity."""
import array
import hashlib
import json
import math
import time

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


def _cosine(a, b):
    if len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(x * x for x in b))
    if na <= 0 or nb <= 0:
        return 0.0
    return dot / (na * nb)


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


def _check_duplicates(conn, tables, checks, active_mems, active_ids,
                      sample_vector_rows, vector_sample_limit, deadline):
    # H-2: Duplicates & Fragment candidates
    frag_evidences = []
    evt_mem_ids = set()
    if 'events' in tables:
        evt_mem_ids.update(row[0] for row in conn.execute(
            "SELECT memory_id FROM events WHERE memory_id IS NOT NULL AND memory_id != ''"))
    if 'event_sources' in tables:
        evt_mem_ids.update(row[0] for row in conn.execute(
            "SELECT memory_id FROM event_sources WHERE memory_id IS NOT NULL AND memory_id != ''"))
    for r in active_mems:
        body = r['body'] or ''
        if len(body.strip()) < 40 and not r['pinned'] and not (r['why_remembered'] or '').strip() and r['id'] not in evt_mem_ids:
            frag_evidences.append({
                'memId': r['id'],
                'label': _safe_title(r['title'] or r['name'], r['id']),
                'note': f"正文仅 {len(body.strip())} 字且无关联事件/原因（待人工确认）",
            })

    duplicate_groups = _exact_duplicate_groups(active_mems)
    seen_dup_pairs = duplicate_groups.keys()
    dup_evidences = [{
        'memId': group[0]['id'],
        'label': f"{_safe_title(group[0]['title'], group[0]['id'])} 等 {len(group)} 条",
        'note': '正文内容完全一致或规范化相同',
    } for group in duplicate_groups.values()]

    # Offline cosine similarity on existing vectors (bounded sample, zero paid calls)
    near_dups = []
    vector_decode_issues = []
    active_title_map = {r['id']: _safe_title(r['title'] or r['name'], r['id']) for r in active_mems}
    if not _deadline_reached(deadline) and sample_vector_rows:
        sample_vecs = []
        for idx, vr in enumerate(sample_vector_rows):
            if idx % 50 == 0:
                _guard(deadline)
            mid = vr['memory_id']
            if mid not in active_ids or not vr['vector']:
                continue
            blob = vr['vector']
            try:
                dim = int(vr['dim'] or 0)
            except (TypeError, ValueError):
                dim = 0
            # A malformed BLOB used to abort the whole scan; record it for H-7 and keep going.
            # The recorded `dim` is authoritative; float32 means dim * 4 bytes.
            if dim <= 0 or len(blob) != dim * 4:
                vector_decode_issues.append({
                    'memId': mid,
                    'label': _safe_title(active_title_map.get(mid, mid), mid),
                    'note': (f'向量字节数 {len(blob)}，与记录的 {dim or "未知"} 维'
                             f'（{dim * 4 if dim > 0 else "未知"} 字节）不符'),
                })
                continue
            arr = array.array('f')
            arr.frombytes(blob)
            if len(arr) != dim:
                vector_decode_issues.append({
                    'memId': mid,
                    'label': _safe_title(active_title_map.get(mid, mid), mid),
                    'note': f'向量元素数 {len(arr)} 与记录维度 {dim} 不符',
                })
                continue
            sample_vecs.append((mid, arr))
            if len(sample_vecs) >= vector_sample_limit:
                break
        for i in range(len(sample_vecs)):
            if time.monotonic() >= deadline:
                break
            id_a, va = sample_vecs[i]
            for j in range(i + 1, len(sample_vecs)):
                id_b, vb = sample_vecs[j]
                if len(va) != len(vb):
                    continue
                sim = _cosine(va, vb)
                if sim >= 0.90:
                    pair = tuple(sorted((id_a, id_b)))
                    if pair not in seen_dup_pairs:
                        near_dups.append((id_a, id_b, sim))
                        dup_evidences.append({
                            'memId': id_a,
                            'label': f"{active_title_map.get(id_a, id_a)} ↔ {active_title_map.get(id_b, id_b)}",
                            'note': f"已有向量余弦相似度 {sim:.2f}（待人工确认，合法短记忆不判错）",
                        })
                if len(near_dups) >= 15:
                    break

    h2_evidences = (dup_evidences + frag_evidences[:10])[:20]
    h2_warn = len(dup_evidences) > 0 or len(frag_evidences) > 0
    checks.append({
        'id': 'H-2',
        'title': '重复记忆与碎片化候选检查',
        'severity': 'warn' if h2_warn else 'good',
        'status_label': f"发现 {len(dup_evidences)} 组重复 / {len(frag_evidences)} 条碎片候选" if h2_warn else '未见重复与碎片积压',
        'impact': (f"发现 {len(dup_evidences)} 组正文重复或高相似记录，及 {len(frag_evidences)} 条无事件关联且无原因的极短记录（仅提示供人工查看，不自动合并删除）。"
                   if h2_warn else '当前未检测到精确重复、近似重复或无归属碎片积压。'),
        'object': 'memories (body_sha256, body) + vectors (offline cosine)',
        'basis': f"精确哈希+规范化全量比对；向量余弦>=0.90 采样上限 {vector_sample_limit} 条",
        'source': 'brain.db (mode=ro)',
        'confidence': '精确重复=高可信；向量相似/碎片=提示级（需人工确认）',
        'evidences': h2_evidences,
    })

    return frag_evidences, vector_decode_issues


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
    relation_linked_ids = set()
    relations_complete = True
    if 'relations' in tables:
        cursor = None
        while True:
            if _deadline_reached(deadline):
                relations_complete = False
                break
            if cursor is None:
                relation_rows = conn.execute(
                    'SELECT memory_id, ord, target_id FROM relations '
                    'ORDER BY memory_id, ord LIMIT 1000').fetchall()
            else:
                relation_rows = conn.execute(
                    'SELECT memory_id, ord, target_id FROM relations '
                    'WHERE memory_id > ? OR (memory_id = ? AND ord > ?) '
                    'ORDER BY memory_id, ord LIMIT 1000',
                    (cursor[0], cursor[0], cursor[1])).fetchall()
            if not relation_rows:
                break
            for rel in relation_rows:
                src, target = rel['memory_id'], rel['target_id']
                if isinstance(src, str) and src in live_ids:
                    relation_linked_ids.add(src)
                if isinstance(target, str):
                    if target in live_ids:
                        relation_linked_ids.add(target)
                    elif src in live_ids:
                        dangling_evidences.append({
                            'category': 'dangling', 'memId': src,
                            'label': f"{src} → {target}",
                            'note': 'relations 目标不存在或已删除（悬空引用，仅报告）',
                            'basis': 'relations.target_id vs memories.id',
                        })
            if len(relation_rows) < 1000:
                break
            last = relation_rows[-1]
            cursor = (last['memory_id'], last['ord'])
    _guard(deadline)
    linked_memory_ids = set(sidecar_linked_ids) | set(relation_linked_ids)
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
    if relations_complete and ('events' in tables or 'sources' in tables or 'quotes' in tables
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
                         f"无 sidecar 关联或关系链接（仅提示，不代表无价值）"),
                'basis': 'memories × events/event_sources/sources/quotes/sidecar_state/relations 反连接',
            })
    elif not relations_complete:
        unlinked_mem_truncated = True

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
    if not relations_complete:
        link_notes.append('关系表未在时限内读完；无关联记忆本次不判定，避免把未扫描的关联报成孤立')
    elif unlinked_mem_truncated or unlinked_event_truncated:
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
        'object': ('sidecar_state.links_json/merged_into、relations、events.memory_id；'
                   'memories × events/sources/quotes/sidecar_state/relations'),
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


def _check_retrieval_index(checks, active_mems, live_ids, vector_rows, vector_identity,
                           dim_counts, vector_decode_issues, deadline):
    configured_model = vector_identity['configured_model']
    stored_embedding_model = vector_identity['stored_model']
    dominant_dim = vector_identity['dominant_dim']
    # H-7: Retrieval index consistency, relative to the stored/configured embedding identity.
    _guard(deadline)
    vec_by_id = {vr['memory_id']: vr for vr in vector_rows}
    vec_issues = list(vector_decode_issues)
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
    for i, r in enumerate(active_mems):
        if i % 500 == 0:
            _guard(deadline)
        mid = r['id']
        vr = vec_by_id.get(mid)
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
            dim = vr['dim']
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
    return vec_by_id
