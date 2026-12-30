"""Build recall turn history and detailed reports from recorded request evidence."""
from pathlib import Path

from veil.core.agent_types import UserError
from veil.core.facts import reportable_cache_tokens
from veil.system.diagnostic_report import read_observations

_PURPOSE_LABELS = {'chat': '日常对话', 'experience': '经历整理', 'judge': '想起判官（历史）'}
_CHAIN_STAGES = (('relationship_base', '关系底座'), ('opening', '开场记忆'), ('relevant_recall', '相关召回'))


def _cards(items):
    return [x if isinstance(x, dict) else {'id': x} for x in items if isinstance(x, (dict, str))]


def _card_id(card):
    return card.get('memory_id') or card.get('id') or ''


def _hub_root_cfg(hub):
    chat = getattr(hub, 'chat', None)
    root = getattr(hub, 'data_root', None) or getattr(getattr(chat, 'store', None), 'root', None)
    return root, getattr(chat, 'cfg', None)


def _stage_info(record, key, label):
    val = record.get(key)
    stage = {'key': key, 'label': label, 'detail': val}
    if val is None:
        return dict(stage, count=None, state='not_run' if record else 'missing')
    if isinstance(val, dict) and val.get('failed'):
        return dict(stage, count=None, state='failed')
    if isinstance(val, dict) and str(val.get('reason') or '').startswith('skipped'):
        return dict(stage, count=0, state='not_run')
    if isinstance(val, dict):
        val = next((val[k] for k in ('injected_items', 'items', 'picked', 'count') if k in val), 0)
    cnt = len(val) if isinstance(val, list) else int(val) if isinstance(val, (int, float)) else int(bool(val))
    return dict(stage, count=cnt, state='hit' if cnt > 0 else 'not_hit')


def _recall_evidence(row, r_dict):
    stages = (*_CHAIN_STAGES, *((k, label) for k, label in (('retrieval', '检索候选'), ('vector', '向量召回（历史）')) if k in r_dict))
    recall_chain = [_stage_info(r_dict, k, lbl) for k, lbl in stages]
    lifecycle = r_dict.get('lifecycle') or {}
    received = lifecycle.get('received')
    cands = _cards(r_dict.get('candidates') or row.get('recall_candidates') or [])
    retrieval = r_dict.get('retrieval') or {}
    pool = cands or _cards(retrieval.get('ids') or r_dict.get('candidate_ids') or r_dict.get('ombre') or []) + _cards(r_dict.get('vector') or [])
    candidates = {_card_id(c): c for c in pool}
    if not cands:
        cands = list(candidates.values())
    selected = received if isinstance(received, list) else r_dict.get('injected', r_dict.get('items') or r_dict.get('memories'))
    injected = _cards(selected or [])
    inj_ids = {_card_id(it) for it in injected}
    candidates.update({_card_id(c): c for c in _cards(r_dict.get('dropped') or [])})
    dropped = [c for k, c in candidates.items() if k not in inj_ids]
    if lifecycle:
        hit = bool(injected) or (lifecycle.get('delivered') and recall_chain[0]['state'] == 'hit')
    else:
        hit = bool(injected) or any(st['state'] == 'hit' for st in recall_chain if st['key'] != 'retrieval')
    return {
        'recall_evidence_state': 'present' if r_dict else 'missing',
        'has_actual_hit': bool(hit),
        'recall_chain': recall_chain, 'candidates': cands,
        **({'passed_candidates': r_dict.get('passed_candidates') or r_dict.get('picked') or (r_dict.get('judge') or {}).get('picked') or []}
           if any(key in r_dict for key in ('passed_candidates', 'picked', 'judge')) else {}),
        'injected': injected, 'dropped_candidates': dropped,
    }


def _build_turn_record(row, ctx_by_rid, recall_by_rid, costs_by_rid):
    rid = str(row.get('request_id') or row.get('id') or '')
    purp = str(row.get('purpose') or row.get('kind') or 'chat')
    prov = ctx_by_rid.get(rid, {})
    usage = row.get('usage') if isinstance(row.get('usage'), dict) else {}
    amounts = []
    for cost in costs_by_rid.get(rid, ()):
        amount = cost.get('amount') if str(cost.get('type')).lower() == 'settle' else None
        if amount is None:
            amount = cost.get('cost_cny')
        if amount is not None:
            amounts.append(float(amount))
    settled_sum = sum(amounts) if amounts else row.get('cost_cny')

    first = lambda *vals: next((v for v in vals if v is not None), None)
    est = first(row.get('estimated_tokens'), prov.get('estimated_input_tokens'), usage.get('estimated_input_tokens'))
    act_in = first(prov.get('actual_input_tokens'), usage.get('actual_input_tokens'))
    act_out = first(prov.get('completion_tokens'), usage.get('completion_tokens'))
    cache_raw = first(prov.get('cached_tokens'), prov.get('cache_read_input_tokens'),
                      usage.get('cached_tokens'), usage.get('cache_read_input_tokens'))
    cache_hit = reportable_cache_tokens(cache_raw, act_in, prov.get('usage_status') or usage.get('usage_status'))

    r_dict = (row['recall'] if isinstance(row.get('recall'), dict) else None) or recall_by_rid.get(rid) or {}
    p_secs = row.get('prompt_sections') or row.get('sections') or []
    return {
        'request_id': rid, 'time': str(row.get('time') or row.get('created_at') or ''),
        'model': str(row.get('model') or '') or '未指定模型', 'purpose': purp,
        'purpose_label': _PURPOSE_LABELS.get(purp, purp),
        'summary': str(row.get('user_preview') or row.get('summary') or row.get('prompt_preview') or '对话轮次'),
        'tokens': {
            'estimated': est, 'actual_input': act_in, 'actual_output': act_out, 'cache_hit': cache_hit,
            'cache_hit_rate': round(cache_hit * 100 / act_in, 1) if cache_hit is not None and act_in else None,
            'memory_tokens': r_dict.get('memory_tokens', (r_dict.get('budget') or {}).get('memory_used')), 'is_estimated_only': act_in is None,
        },
        'cost_cny': round(float(settled_sum), 6) if settled_sum is not None else None, 'recall': r_dict,
        **_recall_evidence(row, r_dict),
        'prompt_sections': p_secs,
        'prompt_sections_source': row.get('prompt_sections_source') or ('snapshot_estimate' if p_secs else 'missing'),
        'raw_available': bool(row),
    }


def _load_recall_indexes(data_root, role_id, *, request_id=''):
    from veil.system.request_snapshots import for_request, recent
    role_dir = Path(data_root) / role_id
    latest = (for_request(data_root, role_id, request_id) or {}).get('steps', [])[-1:] if request_id else recent(data_root, role_id, limit=1000, raw=True)
    dedup_map = {str(r['request_id']): r for r in reversed(latest)}

    def ledger(path, *, cost=False):
        rows, failed = read_observations(path, limit=5000, strict=True)
        if failed:
            raise UserError(f'{path.name} 暂时无法读取或有损坏的记录。')
        for row in rows:
            rid = str((row.get('id') if cost else None) or row.get('request_id') or '')
            if rid and (not request_id or rid == request_id):
                yield rid, row

    ctx_by_rid, latest_sent, costs_by_rid = {}, {}, {}
    for rid, row in ledger(role_dir / 'context-log.jsonl'):
        ctx_by_rid[rid] = row
        if row.get('sent') is not False:
            latest_sent[rid] = row
    recall_by_rid = dict(ledger(role_dir / 'recall-diagnostics.jsonl'))
    for rid, row in ledger(Path(data_root) / 'costs.jsonl', cost=True):
        costs_by_rid.setdefault(rid, []).append(row)
    for rid, row in latest_sent.items():
        if rid not in dedup_map:
            dedup_map[rid] = {'request_id': rid, 'time': row.get('time') or '', 'model': row.get('model') or '',
                              'purpose': row.get('kind') or 'chat', 'step': row.get('step')}
    for rid, row in recall_by_rid.items():
        if rid not in dedup_map and rid not in ctx_by_rid:
            dedup_map[rid] = {'request_id': rid, 'time': row.get('time') or '', 'model': row.get('model') or '',
                              'purpose': row.get('purpose') or 'chat'}
    return list(dedup_map.values()), ctx_by_rid, recall_by_rid, costs_by_rid


def recall_turns(hub, page=1, limit=20, date='', purpose='', model='', status=''):
    data_root, cfg = _hub_root_cfg(hub)
    if data_root is None or cfg is None:
        return {'items': [], 'total': 0, 'page': 1, 'limit': limit, 'trends': [], 'coverage_note': '无可用数据目录'}
    ordered_snaps, ctx_by_rid, recall_by_rid, costs_by_rid = _load_recall_indexes(data_root, cfg.id)
    turns, trend_days = [], {}
    for row in ordered_snaps:
        ts, mdl, purp = str(row.get('time') or row.get('created_at') or ''), str(row.get('model') or ''), str(row.get('purpose') or row.get('kind') or 'chat')
        if (date and not ts.startswith(date)) or (purpose and purpose != purp) or (model and model.lower() not in mdl.lower()):
            continue
        turn = _build_turn_record(row, ctx_by_rid, recall_by_rid, costs_by_rid)
        if (status == 'hit' and not turn['has_actual_hit']) or (status == 'miss' and turn['has_actual_hit']):
            continue
        turns.append(turn)
        if dk := (turn['time'] or '')[:10]:
            td = trend_days.setdefault(dk, {'date': dk, 'turns': 0, 'base_hits': 0, 'mem_tokens_sum': 0})
            td['turns'] += 1
            td['base_hits'] += int(turn['recall_chain'][0]['state'] == 'hit')
            if isinstance(mt := turn['tokens'].get('memory_tokens'), (int, float)):
                td['mem_tokens_sum'] += mt
    turns.sort(key=lambda x: x.get('time', ''), reverse=True)
    p, lim = max(1, int(page)), max(1, min(100, int(limit)))
    return {'items': turns[(p - 1) * lim:p * lim], 'total': len(turns), 'page': p, 'limit': lim,
            'coverage_note': f'已索引最近 {len(ordered_snaps)} 条去重请求记录（支持全量分页）',
            'trends': sorted(trend_days.values(), key=lambda x: x['date'])}


def recall_turn_report(hub, request_id):
    data_root, cfg = _hub_root_cfg(hub)
    if data_root is None or cfg is None or not request_id:
        return {'ok': False, 'error': '未找到对应的轮次记录'}
    ordered_snaps, ctx_by_rid, recall_by_rid, costs_by_rid = _load_recall_indexes(data_root, cfg.id, request_id=str(request_id))
    raw_match = next((r for r in ordered_snaps if str(r.get('request_id') or r.get('id') or '') == str(request_id)), None)
    if raw_match is None:
        return {'ok': False, 'error': '未找到对应的轮次记录'}
    match = _build_turn_record(raw_match, ctx_by_rid, recall_by_rid, costs_by_rid)
    tk = match['tokens']
    cache_str = (f"{tk['cache_hit']}" + (f"（命中率 {tk['cache_hit_rate']}%）" if tk.get('cache_hit_rate') is not None else '')
                 if tk['cache_hit'] is not None else '未记录（上游未返回缓存计量）')
    lines = [
        '# VEIL Brain · 单轮召回与注入诊断报告',
        f"- 时间：{match['time']}",
        f"- 模型：{match['model']} · 用途：{match.get('purpose_label') or match['purpose']}",
        f"- 请求标识：`{match['request_id']}`",
        f"- 对话摘要：{match['summary']}", '',
        '## 1. Token、缓存与成本证据',
        f"- 快照预估 Token：{tk['estimated'] if tk['estimated'] is not None else '未记录'}",
        f"- 实际输入 Token：{tk['actual_input'] if tk['actual_input'] is not None else '未计量（上游未返回 usage）'}",
        f"- 实际输出 Token：{tk['actual_output'] if tk['actual_output'] is not None else '未计量'}",
        f"- 缓存命中 Token：{cache_str}",
        f"- 记忆注入 Token：{tk['memory_tokens'] if tk['memory_tokens'] is not None else '未记录'}",
        f"- 结算费用：{('¥' + str(match['cost_cny'])) if match['cost_cny'] is not None else '暂无结算记录'}",
    ]
    if p_secs := match.get('prompt_sections') or []:
        src_label = '发送前快照估算' if match.get('prompt_sections_source') == 'snapshot_estimate' else '上游计量'
        lines.extend(['', f'## 2. Prompt 分区 Token 分布（{src_label}）',
                      *(f"- {s.get('label') or s.get('name')}: {s.get('tokens', 0)} tokens" for s in p_secs if isinstance(s, dict))])
    if chain := match.get('recall_chain') or []:
        lines.extend(['', '## 3. 召回链路'])
        if match.get('recall_evidence_state') == 'missing':
            lines.append('- 召回追踪证据缺失（该轮未记录召回链路快照）')
        else:
            labels = {'missing': '证据缺失', 'not_run': '未执行', 'failed': '执行失败'}
            for st in chain:
                st_txt = labels.get(st['state'], f"命中 {st['count']} 项" if st['state'] == 'hit' else '未命中')
                lines.append(f"- {st['label']}: {st_txt}")
    cands, inj, dropped = match.get('candidates') or [], match.get('injected') or [], match.get('dropped_candidates') or []
    lines.extend(['', '## 4. 候选检索与最终注入对比', f"- 候选召回：{len(cands)} 条 · 最终注入：{len(inj)} 条 · 未入选：{len(dropped)} 条"])
    if (match['recall'].get('lifecycle') or {}).get('rolled_back'):
        lines.append('- 本轮已回滚，注入数按模型收到的记忆计算。')
    if inj:
        lines.append('- 最终注入记忆：' + '、'.join(str(x.get('title') or _card_id(x)) for x in inj))
    if dropped:
        lines.append('- 未入选候选：' + '、'.join(f"{x.get('title') or _card_id(x)}({x.get('drop_reason') or x.get('reason') or '未记录未入选原因'})" for x in dropped))
    return {'ok': True, 'markdown': '\n'.join(lines), 'turn': match}
