"""Build recall turn history and detailed reports from recorded request evidence."""
from collections import deque
import json
from pathlib import Path

from veil.core.agent_types import UserError
from veil.core.facts import reportable_cache_tokens


def _read_all_jsonl(path, max_rows=5000):
    if not path:
        return []
    rows = deque(maxlen=max_rows or None)
    try:
        with Path(path).open(encoding='utf-8') as fh:
            for line_number, line in enumerate(fh, 1):
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                    if not isinstance(obj, dict):
                        raise ValueError('expected record')
                except ValueError as exc:
                    raise UserError(f'{Path(path).name} 第 {line_number} 行无法读取。') from exc
                rows.append(obj)
    except FileNotFoundError:
        return []
    except (OSError, UnicodeError) as exc:
        raise UserError(f'{Path(path).name} 暂时无法读取。') from exc
    return rows


def _build_turn_record(row, ctx_by_rid, recall_by_rid, costs_by_rid):
    rid = str(row.get('request_id') or row.get('id') or '')
    ts = str(row.get('time') or row.get('created_at') or '')
    mdl = str(row.get('model') or '')
    purp = str(row.get('purpose') or row.get('kind') or 'chat')

    ctx_rows = ctx_by_rid.get(rid) or []
    prov = ctx_rows[-1] if ctx_rows else {}
    row_usage = row.get('usage') if isinstance(row.get('usage'), dict) else {}

    # Sum settled costs from costs.jsonl (uses 'amount' for type=='settle', or 'cost_cny')
    c_rows = costs_by_rid.get(rid) or []
    settled_sum = 0.0
    has_cost = False
    for c in c_rows:
        ctype = str(c.get('type') or '').lower()
        if ctype == 'settle' and c.get('amount') is not None:
            settled_sum += float(c['amount'])
            has_cost = True
        elif c.get('cost_cny') is not None:
            settled_sum += float(c['cost_cny'])
            has_cost = True
    if not has_cost and row.get('cost_cny') is not None:
        settled_sum = float(row['cost_cny'])
        has_cost = True

    est_tokens = row.get('estimated_tokens')
    if est_tokens is None:
        est_tokens = prov.get('estimated_input_tokens')
    if est_tokens is None:
        est_tokens = row_usage.get('estimated_input_tokens')

    act_in = prov.get('actual_input_tokens') if prov.get('actual_input_tokens') is not None else row_usage.get('actual_input_tokens')
    act_out = prov.get('completion_tokens') if prov.get('completion_tokens') is not None else row_usage.get('completion_tokens')

    cache_hit = prov.get('cached_tokens')
    if cache_hit is None:
        cache_hit = prov.get('cache_read_input_tokens')
    if cache_hit is None:
        cache_hit = row_usage.get('cached_tokens')
    if cache_hit is None:
        cache_hit = row_usage.get('cache_read_input_tokens')

    # Recall evidence: prefer explicit recall dict on row or recall-diagnostics.jsonl
    raw_recall = row.get('recall') if isinstance(row.get('recall'), dict) else None
    diag_recall = recall_by_rid.get(rid)
    recall_info = raw_recall or diag_recall
    has_recall_evidence = isinstance(recall_info, dict) and len(recall_info) > 0
    r_dict = recall_info if isinstance(recall_info, dict) else {}

    def _stage_info(key, label):
        if not has_recall_evidence:
            return {'key': key, 'label': label, 'count': None, 'state': 'missing', 'detail': None}
        val = r_dict.get(key)
        if val is None:
            return {'key': key, 'label': label, 'count': None, 'state': 'not_run', 'detail': None}
        if isinstance(val, dict) and str(val.get('reason') or '').startswith('skipped'):
            return {'key': key, 'label': label, 'count': 0, 'state': 'not_run', 'detail': val}
        if isinstance(val, list):
            cnt = len(val)
        elif isinstance(val, dict):
            if isinstance(val.get('items'), list):
                cnt = len(val['items'])
            elif isinstance(val.get('picked'), list):
                cnt = len(val['picked'])
            else:
                cnt = int(val.get('count') or 0)
        elif isinstance(val, (int, float)):
            cnt = int(val)
        else:
            cnt = 1 if val else 0
        return {'key': key, 'label': label, 'count': cnt, 'state': 'hit' if cnt > 0 else 'not_hit', 'detail': val}

    recall_chain = [
        _stage_info('relationship_base', '关系底座'),
        _stage_info('opening', '开场记忆'),
        _stage_info('relevant_recall', '相关召回'),
        _stage_info('vector', '向量召回'),
    ]

    candidates = r_dict.get('candidates') or row.get('recall_candidates') or []
    passed_candidates = r_dict.get('passed_candidates') or r_dict.get('picked') or []
    injected = r_dict.get('injected') or r_dict.get('items') or r_dict.get('memories') or []
    injected_ids = {str(it.get('memory_id') or it.get('id') or '') for it in injected if isinstance(it, dict)}
    dropped_candidates = r_dict.get('dropped') or [
        c for c in candidates
        if isinstance(c, dict) and str(c.get('memory_id') or c.get('id') or '') not in injected_ids
    ]

    mem_tokens = r_dict.get('memory_tokens')
    has_actual_hit = bool(injected) or any((st['count'] or 0) > 0 for st in recall_chain)

    prompt_sections = row.get('prompt_sections') or row.get('sections') or []
    prompt_sections_source = row.get('prompt_sections_source') or ('snapshot_estimate' if prompt_sections else 'missing')

    cache_hit = reportable_cache_tokens(cache_hit, act_in, prov.get('usage_status') or row_usage.get('usage_status'))
    cache_hit_rate = round(cache_hit * 100 / act_in, 1) if cache_hit is not None and act_in else None

    return {
        'request_id': rid,
        'time': ts,
        'model': mdl or '未指定模型',
        'purpose': purp,
        'purpose_label': {'chat': '日常对话', 'experience': '经历整理', 'judge': '想起判官'}.get(purp, purp),
        'summary': str(row.get('user_preview') or row.get('summary') or row.get('prompt_preview') or '对话轮次'),
        'tokens': {
            'estimated': est_tokens,
            'actual_input': act_in,
            'actual_output': act_out,
            'cache_hit': cache_hit,
            'cache_hit_rate': cache_hit_rate,
            'memory_tokens': mem_tokens,
            'is_estimated_only': act_in is None,
        },
        'cost_cny': round(settled_sum, 6) if has_cost else None,
        'recall': r_dict,
        'recall_evidence_state': 'present' if has_recall_evidence else 'missing',
        'has_actual_hit': has_actual_hit,
        'recall_chain': recall_chain,
        'candidates': candidates,
        'passed_candidates': passed_candidates,
        'injected': injected,
        'dropped_candidates': dropped_candidates,
        'prompt_sections': prompt_sections,
        'prompt_sections_source': prompt_sections_source,
        'raw_available': bool(row),
    }


def _load_recall_indexes(data_root, role_id, *, request_id=''):
    role_dir = Path(data_root) / role_id
    raw_snaps = []
    snap_dir = role_dir / 'request-snapshots'
    if request_id:
        from veil.system.request_snapshots import for_request

        snapshot = for_request(data_root, role_id, request_id)
        if snapshot:
            raw_snaps = snapshot['steps'][-1:]
    elif snap_dir.is_dir():
        try:
            snap_entries = []
            for p in snap_dir.glob('*.json'):
                try:
                    mtime = p.stat().st_mtime
                except OSError:
                    continue
                snap_entries.append((mtime, p))
            snap_entries.sort(key=lambda item: item[0], reverse=True)
            for _, sp in reversed(snap_entries[:1000]):
                try:
                    rec = json.loads(sp.read_text(encoding='utf-8'))
                except (OSError, ValueError):
                    continue
                if isinstance(rec, dict):
                    if rec.get('sent') is False:
                        continue
                    if not rec.get('request_id'):
                        rec['request_id'] = sp.name.split('.', 1)[0]
                    raw_snaps.append(rec)
        except OSError:
            pass

    # Deduplicate multi-step snapshots by request_id (keep latest step per request_id)
    dedup_map = {}
    ordered_snaps = []
    for row in raw_snaps:
        if not isinstance(row, dict) or row.get('sent') is False:
            continue
        rid = str(row.get('request_id') or row.get('id') or '')
        if rid:
            dedup_map[rid] = row
        else:
            ordered_snaps.append(row)

    ctx_by_rid = {}
    for cr in _read_all_jsonl(role_dir / 'context-log.jsonl', max_rows=5000):
        rid = str(cr.get('request_id') or '')
        if rid and (not request_id or request_id == rid):
            ctx_by_rid.setdefault(rid, []).append(cr)

    recall_by_rid = {}
    for rr in _read_all_jsonl(role_dir / 'recall-diagnostics.jsonl', max_rows=5000):
        rid = str(rr.get('request_id') or '')
        if rid and (not request_id or request_id == rid):
            recall_by_rid[rid] = rr

    costs_by_rid = {}
    for cor in _read_all_jsonl(Path(data_root) / 'costs.jsonl', max_rows=5000):
        rid = str(cor.get('id') or cor.get('request_id') or '')
        if rid and (not request_id or request_id == rid):
            costs_by_rid.setdefault(rid, []).append(cor)

    # Synthesize base turn rows for historical context-log / recall-diagnostics turns
    # that do not have a request-snapshot file on disk. Skip turns where context-log
    # explicitly records sent=False (never actually sent to the model).
    unsent_rids = set()
    for rid, ctx_list in ctx_by_rid.items():
        sent_rows = [c for c in ctx_list if c.get('sent') is not False]
        if not sent_rows:
            unsent_rids.add(rid)
            continue
        if rid not in dedup_map:
            latest = sent_rows[-1]
            dedup_map[rid] = {
                'request_id': rid,
                'time': latest.get('time') or '',
                'model': latest.get('model') or '',
                'purpose': latest.get('kind') or 'chat',
                'step': latest.get('step'),
            }
    for rid, rr in recall_by_rid.items():
        if rid not in dedup_map and rid not in unsent_rids:
            dedup_map[rid] = {
                'request_id': rid,
                'time': rr.get('time') or '',
                'model': rr.get('model') or '',
                'purpose': rr.get('purpose') or 'chat',
            }

    ordered_snaps.extend(dedup_map.values())
    return ordered_snaps, ctx_by_rid, recall_by_rid, costs_by_rid


def recall_turns(hub, page=1, limit=20, date='', purpose='', model='', status=''):
    """Paginated per-turn recall, injection, token & cost observability + historical trends (single-pass indexed)."""
    chat = getattr(hub, 'chat', None)
    cfg = getattr(chat, 'cfg', None)
    store = getattr(chat, 'store', None)
    data_root = getattr(hub, 'data_root', None) or (getattr(store, 'root', None) if store is not None else None)
    if data_root is None or cfg is None:
        return {'items': [], 'total': 0, 'page': 1, 'limit': limit, 'trends': [], 'coverage_note': '无可用数据目录'}

    ordered_snaps, ctx_by_rid, recall_by_rid, costs_by_rid = _load_recall_indexes(data_root, cfg.id)

    # Filter & build trends in a single pass without O(N) trace calls
    filtered_rows = []
    for row in ordered_snaps:
        ts = str(row.get('time') or row.get('created_at') or '')
        mdl = str(row.get('model') or '')
        purp = str(row.get('purpose') or row.get('kind') or 'chat')
        if date and not ts.startswith(date):
            continue
        if purpose and purpose != purp:
            continue
        if model and model.lower() not in mdl.lower():
            continue
        filtered_rows.append(row)

    turns = []
    trend_days = {}
    for row in filtered_rows:
        turn = _build_turn_record(row, ctx_by_rid, recall_by_rid, costs_by_rid)
        if status == 'hit' and not turn['has_actual_hit']:
            continue
        if status == 'miss' and turn['has_actual_hit']:
            continue
        turns.append(turn)

        dk = (turn['time'] or '')[:10]
        if dk:
            td = trend_days.setdefault(dk, {'date': dk, 'turns': 0, 'base_hits': 0, 'mem_tokens_sum': 0})
            td['turns'] += 1
            for st in turn['recall_chain']:
                if st['key'] == 'relationship_base' and (st['count'] or 0) > 0:
                    td['base_hits'] += 1
            mt = turn['tokens'].get('memory_tokens')
            if isinstance(mt, (int, float)):
                td['mem_tokens_sum'] += mt

    turns.sort(key=lambda x: x.get('time', ''), reverse=True)
    total = len(turns)
    p = max(1, int(page))
    lim = max(1, min(100, int(limit)))
    start = (p - 1) * lim
    return {
        'items': turns[start:start + lim],
        'total': total,
        'page': p,
        'limit': lim,
        'coverage_note': f'已索引最近 {len(ordered_snaps)} 条去重请求记录（支持全量分页）',
        'trends': sorted(trend_days.values(), key=lambda x: x['date']),
    }


def recall_turn_report(hub, request_id):
    """Deterministic single-turn recall & token/cost diagnostic report (direct request_id lookup, not limited by pagination)."""
    chat = getattr(hub, 'chat', None)
    cfg = getattr(chat, 'cfg', None)
    store = getattr(chat, 'store', None)
    data_root = getattr(hub, 'data_root', None) or (getattr(store, 'root', None) if store is not None else None)
    if data_root is None or cfg is None or not request_id:
        return {'ok': False, 'error': '未找到对应的轮次记录'}

    ordered_snaps, ctx_by_rid, recall_by_rid, costs_by_rid = _load_recall_indexes(
        data_root, cfg.id, request_id=str(request_id))
    raw_match = next((r for r in ordered_snaps if str(r.get('request_id') or r.get('id') or '') == str(request_id)), None)
    if raw_match is None:
        return {'ok': False, 'error': '未找到对应的轮次记录'}

    match = _build_turn_record(raw_match, ctx_by_rid, recall_by_rid, costs_by_rid)
    tk = match['tokens']
    cache_str = (
        f"{tk['cache_hit']}" + (f"（命中率 {tk['cache_hit_rate']}%）" if tk.get('cache_hit_rate') is not None else '')
        if tk['cache_hit'] is not None else '未记录（上游未返回缓存计量）'
    )
    lines = [
        '# VEIL Brain · 单轮召回与注入诊断报告',
        f"- 时间：{match['time']}",
        f"- 模型：{match['model']} · 用途：{match.get('purpose_label') or match['purpose']}",
        f"- 请求标识：`{match['request_id']}`",
        f"- 对话摘要：{match['summary']}",
        '',
        '## 1. Token、缓存与成本证据',
        f"- 快照预估 Token：{tk['estimated'] if tk['estimated'] is not None else '未记录'}",
        f"- 实际输入 Token：{tk['actual_input'] if tk['actual_input'] is not None else '未计量（上游未返回 usage）'}",
        f"- 实际输出 Token：{tk['actual_output'] if tk['actual_output'] is not None else '未计量'}",
        f"- 缓存命中 Token：{cache_str}",
        f"- 记忆注入 Token：{tk['memory_tokens'] if tk['memory_tokens'] is not None else '未记录'}",
        f"- 结算费用：{('¥' + str(match['cost_cny'])) if match['cost_cny'] is not None else '暂无结算记录'}",
    ]

    p_secs = match.get('prompt_sections') or []
    src_label = '发送前快照估算' if match.get('prompt_sections_source') == 'snapshot_estimate' else '上游计量'
    if p_secs:
        lines.extend(['', f'## 2. Prompt 分区 Token 分布（{src_label}）'])
        for sec in p_secs:
            if isinstance(sec, dict):
                lines.append(f"- {sec.get('label') or sec.get('name')}: {sec.get('tokens', 0)} tokens")

    chain = match.get('recall_chain') or []
    if chain:
        lines.extend(['', '## 3. 召回链路'])
        if match.get('recall_evidence_state') == 'missing':
            lines.append('- 召回追踪证据缺失（该轮未记录召回链路快照）')
        else:
            for st in chain:
                if st['state'] == 'missing':
                    st_txt = '证据缺失'
                elif st['state'] == 'not_run':
                    st_txt = '未执行'
                elif st['state'] == 'hit':
                    st_txt = f"命中 {st['count']} 项"
                else:
                    st_txt = '未命中'
                lines.append(f"- {st['label']}: {st_txt}")

    cands = match.get('candidates') or []
    inj = match.get('injected') or []
    dropped = match.get('dropped_candidates') or []
    lines.extend([
        '',
        '## 4. 候选检索与最终注入对比',
        f"- 候选召回：{len(cands)} 条 · 最终注入：{len(inj)} 条 · 未入选：{len(dropped)} 条",
    ])
    if inj:
        lines.append('- 最终注入记忆：' + '、'.join(str(x.get('title') or x.get('memory_id') or '') for x in inj if isinstance(x, dict)))
    if dropped:
        lines.append('- 未入选候选：' + '、'.join(
            f"{x.get('title') or x.get('memory_id') or ''}({x.get('drop_reason') or '未记录未入选原因'})"
            for x in dropped if isinstance(x, dict)
        ))

    return {'ok': True, 'markdown': '\n'.join(lines), 'turn': match}
