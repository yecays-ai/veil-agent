"""P7-S4 console: Brain status, experience provenance, feedback management, recall diagnostics and health checks.

All functions read the role's existing files and the live consolidator/provider. No network, model
or production-data access; feedback deletion is append-only so backups cannot resurrect removed rows.
"""
from __future__ import annotations

import difflib
import json
from datetime import datetime, timezone
from pathlib import Path

from veil.brain.experience_feedback import (
    ExperienceFeedbackLedger,
    is_low_risk_trial,
)
from veil.brain.experience_provider import DEFAULTS as P7_DEFAULTS


def _now():
    return datetime.now().astimezone().isoformat(timespec='seconds')


def _norm(text):
    return ' '.join(str(text or '').split()).strip().lower()


def _role_dir(hub, cfg):
    store = getattr(hub, 'chat', None)
    store = getattr(store, 'store', None)
    root = getattr(hub, 'data_root', None) or getattr(store, 'root', None)
    if root is None or cfg is None:
        return None
    return Path(root) / str(getattr(cfg, 'id', '') or '')


def _consolidator(hub):
    return getattr(getattr(hub, 'chat', None), 'consolidation', None)


def _provider(hub):
    return getattr(getattr(hub, 'chat', None), 'experience_hint_provider', None)


def _ledger(hub):
    ledger = getattr(getattr(hub, 'chat', None), 'experience_feedback', None)
    if ledger is not None:
        return ledger
    cons = _consolidator(hub)
    return getattr(cons, 'feedback_ledger', None) if cons is not None else None


def _candidates(cons):
    if cons is None:
        return []
    try:
        return list(cons.list_experience_candidates(limit=200))
    except Exception:
        return []


def _state(cons):
    if cons is None:
        return {}
    try:
        return cons._load_state()
    except Exception:
        return {}


def _feedback_rows(hub):
    ledger = _ledger(hub)
    if ledger is None:
        return []
    try:
        return list(ledger.read_all())
    except Exception:
        return []


def _active_feedback(hub):
    ledger = _ledger(hub)
    if ledger is None:
        return []
    try:
        return list(ledger.read_active_rows())
    except Exception:
        return []


def _diff(old, new):
    old_lines = str(old or '').splitlines()
    new_lines = str(new or '').splitlines()
    return list(difflib.unified_diff(old_lines, new_lines, fromfile='旧版', tofile='新版', lineterm=''))[:40]


def experience_injection_status(hub):
    """P7 toggles, revision, live effectiveness and candidate counts for the Brain card."""
    provider = _provider(hub)
    cons = _consolidator(hub)
    if provider is None:
        return {'available': False, 'error': 'P7 Provider 尚未接入当前角色'}
    try:
        settings = provider.settings()
        revision = provider.settings_revision()
    except Exception as exc:
        return {'available': False, 'error': type(exc).__name__}
    candidates = _candidates(cons)
    counts = {
        'total': len(candidates),
        'confirmed': sum(1 for item in candidates if item.get('status') == 'confirmed'),
        'uncertain': sum(1 for item in candidates if item.get('status') == 'uncertain'),
        'outdated': sum(1 for item in candidates if item.get('status') == 'outdated'),
        'vetoed': sum(1 for item in candidates if item.get('status') == 'vetoed'),
        'trials': sum(1 for item in candidates if item.get('experience_type') == 'unverified_improvement'
                      and item.get('status') == 'uncertain'),
    }
    injectable_all = [item for item in candidates
                      if item.get('status') == 'confirmed'
                      and item.get('experience_type') != 'unverified_improvement']
    injectable = injectable_all
    try:
        states = provider.validator.validate_many(injectable_all)
        injectable = [item for item, state in zip(injectable_all, states)
                      if state in ('valid', 'partial_stale')]
    except Exception:
        injectable = injectable_all
    counts['injectable'] = len(injectable)
    counts['evidence_filtered'] = max(0, len(injectable_all) - len(injectable))
    if not settings.get('enabled'):
        effective = {'code': 'disabled', 'status_text': '已关闭（默认关闭）',
                     'reason': '总开关关闭；不查询候选、不注入、不产生额外费用'}
    elif not injectable:
        if injectable_all:
            effective = {'code': 'enabled_evidence_filtered',
                         'status_text': '已开启 · 已确认经验暂无有效证据',
                         'reason': f'{len(injectable_all)} 条已确认经验因证据失效/未验证被拦截'}
        else:
            effective = {'code': 'enabled_no_candidates',
                         'status_text': '已开启 · 尚无已确认经验',
                         'reason': '没有可触发的已确认经验；候选确认后下一轮自动生效'}
    else:
        reasons = []
        if not settings.get('allow_in_autonomy', True):
            reasons.append('自主活动已关闭')
        if not settings.get('allow_tool_step_recheck', True):
            reasons.append('工具步骤补检已关闭')
        effective = {'code': 'enabled_ready',
                     'status_text': f"已开启 · {len(injectable)} 条可触发",
                     'reason': '；'.join(reasons) if reasons else '下一轮对话按情境匹配注入'}
    gate_day = str(getattr(provider, '_gate_day', '') or '')
    gate_spent = getattr(provider, '_gate_spent', 0.0)
    try:
        gate_spent = round(float(gate_spent or 0.0), 6)
    except (TypeError, ValueError):
        gate_spent = 0.0
    return {
        'available': True,
        'settings': settings,
        'settings_revision': revision,
        'defaults': dict(P7_DEFAULTS),
        'effective': effective,
        'counts': counts,
        'candidates': injectable[:8],
        'budget': {
            'gate_day': gate_day,
            'gate_spent_cny': gate_spent,
            'gate_daily_cap_cny': settings.get('semantic_gate_daily_budget_cny', 0.02),
            'gate_enabled': bool(settings.get('semantic_gate_enabled')),
        },
        'persistence_path': provider.settings_path(),
    }


def set_experience_injection_settings(hub, values, *, expected_revision=None):
    provider = _provider(hub)
    if provider is None:
        return {'ok': False, 'status_code': 503, 'error': 'P7 Provider 尚未接入当前角色'}
    try:
        result = provider.update_settings(values if isinstance(values, dict) else {},
                                          expected_revision=expected_revision)
    except Exception as exc:
        return {'ok': False, 'status_code': 500, 'error': type(exc).__name__}
    return {**result, 'experience_injection': experience_injection_status(hub)}


def _history(cons, target):
    rows = _candidates(cons)
    by_id = {item.get('id'): item for item in rows}
    chain = [target]
    seen = {target.get('id')}
    current = target
    while current.get('supersedes'):
        prior = by_id.get(current['supersedes'])
        if prior is None or prior.get('id') in seen:
            break
        chain.insert(0, prior)
        seen.add(prior.get('id'))
        current = prior
    current = target
    while current.get('superseded_by'):
        nxt = by_id.get(current['superseded_by'])
        if nxt is None or nxt.get('id') in seen:
            break
        chain.append(nxt)
        seen.add(nxt.get('id'))
        current = nxt
    history = []
    for index, item in enumerate(chain):
        prev = chain[index - 1] if index else None
        history.append({
            'id': item.get('id'),
            'status': item.get('status'),
            'experience_type': item.get('experience_type'),
            'promoted_by': item.get('promoted_by'),
            'created_at': item.get('created_at'),
            'updated_at': item.get('updated_at'),
            'guidance': item.get('guidance'),
            'trigger_condition': item.get('trigger_condition'),
            'exceptions': list(item.get('exceptions') or []),
            'supersedes': item.get('supersedes'),
            'superseded_by': item.get('superseded_by'),
            'diff_from_previous': _diff(prev.get('guidance'), item.get('guidance')) if prev else [],
            'trigger_diff_from_previous': _diff(prev.get('trigger_condition'),
                                                item.get('trigger_condition')) if prev else [],
        })
    return history


def experience_detail(hub, exp_id):
    cons = _consolidator(hub)
    target = next((item for item in _candidates(cons) if item.get('id') == exp_id), None)
    if target is None:
        return {'ok': False, 'error': '经验不存在'}
    ledger = _ledger(hub)
    trial_id = ''
    if ledger is not None:
        try:
            trial_id = ledger.trial_for_exp(exp_id)
        except Exception:
            trial_id = ''
    feedback = [row for row in _active_feedback(hub) if str(row.get('exp_id') or '') == exp_id]
    verification = target.get('verification') if isinstance(target.get('verification'), dict) else {}
    return {
        'ok': True,
        'experience': target,
        'verification': verification,
        'history': _history(cons, target),
        'trial': {
            'trial_id': trial_id,
            'eligible': is_low_risk_trial(target),
            'state': 'graduated' if target.get('experience_type') == 'success' and target.get('origin') == 'trial_graduation'
            else ('active' if trial_id else 'none'),
        },
        'feedback_summary': {
            'active': len(feedback),
            'positive': sum(1 for row in feedback if row.get('outcome') == 'positive'),
            'negative': sum(1 for row in feedback if row.get('outcome') == 'negative'),
            'reflections': sum(1 for row in feedback if row.get('event_type') == 'reflection'),
            'exposures': sum(1 for row in feedback if row.get('event_type') == 'delivery_sent'),
        },
    }


def feedback_view(hub, *, exp_id='', limit=300):
    ledger = _ledger(hub)
    if ledger is None:
        return {'available': False, 'items': [], 'error': '反馈账本尚未接入'}
    rows = _feedback_rows(hub)
    active_ids = {str(row.get('event_id') or '') for row in _active_feedback(hub)}
    tombstones = {}
    for row in rows:
        target = str(row.get('removed_event_id') or '')
        if target:
            tombstones[target] = row
    items = []
    for row in rows:
        if row.get('event_type') in ('feedback_removed', 'feedback_restored'):
            continue
        if exp_id and str(row.get('exp_id') or '') != exp_id:
            continue
        event_id = str(row.get('event_id') or '')
        tomb = tombstones.get(event_id)
        items.append({
            'event_id': event_id,
            'exp_id': str(row.get('exp_id') or ''),
            'event_type': str(row.get('event_type') or ''),
            'at': str(row.get('at') or ''),
            'request_id': str(row.get('request_id') or ''),
            'outcome': str(row.get('outcome') or ''),
            'stance': str(row.get('stance') or ''),
            'tier': str(row.get('evidence_tier') or ''),
            'trial_id': str(row.get('trial_id') or ''),
            'tool': str(row.get('tool') or ''),
            'state': str(row.get('state') or ''),
            'detail': str(row.get('detail') or row.get('basis') or '')[:240],
            'removed': event_id not in active_ids,
            'removal': ({'at': str(tomb.get('at') or ''), 'actor': str(tomb.get('actor') or ''),
                         'note': str(tomb.get('note') or '')} if tomb else None),
        })
    items.sort(key=lambda item: item.get('at') or '', reverse=True)
    items = items[:max(1, min(1000, int(limit or 300)))]
    return {
        'available': True,
        'items': items,
        'counts': {
            'total': len(items),
            'active': sum(1 for item in items if not item['removed']),
            'removed': sum(1 for item in items if item['removed']),
        },
    }


def _demote_lost_objective_basis(cons):
    """A removed feedback row must not leave an objective promotion standing on vanished evidence."""
    ledger = getattr(cons, 'feedback_ledger', None)
    if ledger is None:
        return []
    active = ledger.read_active_rows()
    with cons.mutex:
        state = cons._load_state()
        changed = []
        for row in state.get('experience_candidates') or ():
            if not isinstance(row, dict) or row.get('status') != 'confirmed':
                continue
            if row.get('promoted_by') != 'objective_corroboration':
                continue
            exp_id = str(row.get('id') or '')
            related = [item for item in active if str(item.get('exp_id') or '') == exp_id]
            domain = str(row.get('domain') or '')
            if domain == 'commitment_accountability':
                keep = any(item.get('event_type') == 'commitment_outcome'
                           and item.get('outcome') == 'positive' for item in related)
            else:
                positives = {str(item.get('run_key') or item.get('request_id') or '')
                             for item in related
                             if item.get('event_type') == 'tool_outcome' and item.get('outcome') == 'positive'}
                negatives = [item for item in related
                             if item.get('event_type') == 'tool_outcome' and item.get('outcome') == 'negative']
                keep = len({key for key in positives if key}) >= 2 and not negatives
            if keep:
                continue
            row['status'] = 'uncertain'
            row['promoted_by'] = ''
            row['updated_at'] = _now()
            verification = row.setdefault('verification', {})
            verification['review_flag'] = True
            verification['demoted_reason'] = 'feedback_removed'
            changed.append(exp_id)
        if changed:
            cons._save_state(state)
        return changed


def remove_feedback(hub, event_ids, *, action='remove', note=''):
    ledger = _ledger(hub)
    if ledger is None:
        return {'ok': False, 'status_code': 503, 'error': '反馈账本尚未接入'}
    if action not in ('remove', 'restore'):
        return {'ok': False, 'status_code': 400, 'error': 'action 只能是 remove 或 restore'}
    written = ledger.remove_events(event_ids, action=action, note=note)
    cons = _consolidator(hub)
    demoted = []
    if cons is not None:
        try:
            cons.sync_feedback_stats(reconcile=False)
        except Exception:
            pass
        try:
            demoted = _demote_lost_objective_basis(cons)
        except Exception:
            demoted = []
    return {
        'ok': True,
        'changed': len(written),
        'demoted': demoted,
        'feedback': feedback_view(hub, limit=1000),
        'experience_injection': experience_injection_status(hub),
    }


def recall_diagnostics(hub, *, limit=30):
    """Recent requests with the real P7 slot debug and the ledger rows tied to each request."""
    cfg = getattr(getattr(hub, 'chat', None), 'cfg', None)
    role_dir = _role_dir(hub, cfg)
    if role_dir is None:
        return {'available': False, 'items': []}
    path = role_dir / 'context-log.jsonl'
    rows = []
    try:
        with path.open('r', encoding='utf-8', errors='replace') as handle:
            for line in handle:
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if isinstance(item, dict) and isinstance(item.get('p7_experience_hints'), dict):
                    rows.append(item)
    except OSError:
        return {'available': False, 'items': []}
    rows = rows[-max(1, min(200, int(limit or 30))):]
    candidates = {item.get('id'): item for item in _candidates(_consolidator(hub))}
    feedback = _feedback_rows(hub)
    out = []
    for row in reversed(rows):
        debug = row.get('p7_experience_hints') or {}
        request_id = str(row.get('request_id') or '')
        items = []
        for item in debug.get('injected_items') or ():
            exp_id = str(item.get('id') or '')
            cand = candidates.get(exp_id) or {}
            items.append({
                'id': exp_id,
                'trigger_condition': cand.get('trigger_condition', ''),
                'guidance': cand.get('guidance', ''),
                'status': cand.get('status', ''),
                'tier': cand.get('origin_evidence_tier', ''),
                'match_score': item.get('match_score'),
                'superseded_by': cand.get('superseded_by', ''),
            })
        ledger_rows = [item for item in feedback if str(item.get('request_id') or '') == request_id]
        out.append({
            'request_id': request_id,
            'time': str(row.get('time') or ''),
            'autonomy_run_id': str(row.get('autonomy_run_id') or ''),
            'status': str(debug.get('status') or 'unknown'),
            'selected': int(debug.get('selected') or 0),
            'used_tokens': int(debug.get('used_tokens') or 0),
            'budget_tokens': int(debug.get('budget_tokens') or 0),
            'provider_selected': int(debug.get('provider_selected') or 0),
            'filter_reasons': list(debug.get('filter_reasons') or ()),
            'injected_items': items,
            'trial': debug.get('trial') if isinstance(debug.get('trial'), dict) else None,
            'delivery': [{
                'event_type': str(item.get('event_type') or ''),
                'exp_id': str(item.get('exp_id') or ''),
                'outcome': str(item.get('outcome') or ''),
                'tool': str(item.get('tool') or ''),
                'state': str(item.get('state') or ''),
                'trial_id': str(item.get('trial_id') or ''),
            } for item in ledger_rows],
        })
    return {'available': True, 'items': out, 'count': len(out)}


def _read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def _read_jsonl(path, limit=5000):
    out = []
    try:
        with Path(path).open('r', encoding='utf-8', errors='replace') as handle:
            for line in handle:
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if isinstance(item, dict):
                    out.append(item)
    except OSError:
        return []
    return out[-limit:]


def _check(check_id, title, severity, status_label, reason, evidences, action):
    return {
        'id': check_id,
        'title': title,
        'severity': severity,
        'status_label': status_label,
        'reason': reason,
        'evidences': [str(item) for item in evidences if item][:8],
        'action': action,
    }


def health_checks(role_dir):
    """Nine P7 health probes used by H-8; each returns reason, evidence and a handling entry."""
    role_dir = Path(role_dir)
    settings = _read_json(role_dir / 'experience-injection.json')
    state = _read_json(role_dir / 'cognitive-consolidation-state.json')
    feedback = _read_jsonl(role_dir / 'experience-feedback.jsonl')
    context = _read_jsonl(role_dir / 'context-log.jsonl', 2000)
    errors = _read_jsonl(role_dir / 'experience-feedback-errors.jsonl', 200)
    candidates = [row for row in (state.get('experience_candidates') or []) if isinstance(row, dict)]
    by_id = {row.get('id'): row for row in candidates}
    vetoed = [str(item) for item in (state.get('vetoed_experiences') or []) if str(item).strip()]
    checks = []

    revived = []
    for row in candidates:
        if row.get('status') != 'confirmed':
            continue
        guidance = _norm(row.get('guidance'))
        if guidance and any(_norm(item) == guidance or (_norm(item) and _norm(item) in guidance)
                            for item in vetoed):
            revived.append(str(row.get('id') or ''))
    checks.append(_check(
        'P7-1', '已否决经验异常复活', 'error' if revived else 'good',
        f'{len(revived)} 条已否决内容仍为已确认' if revived else '未发现复活',
        '确认候选与其否决账本交叉核对。' if revived else '否决账本中的条目均未以确认态出现。',
        revived, '关系与成长 → 对该经验执行否决/标记过时' if revived else '',
    ))

    injected = {}
    for row in context:
        if row.get('sent') is False:
            continue
        debug = row.get('p7_experience_hints') or {}
        for item in debug.get('injected_items') or ():
            if isinstance(item, dict) and item.get('id'):
                injected.setdefault(str(item['id']), []).append(str(row.get('request_id') or ''))
    stale_injected = []
    for exp_id, requests in injected.items():
        cand = by_id.get(exp_id) or {}
        verification = cand.get('verification') if isinstance(cand.get('verification'), dict) else {}
        if (verification.get('review_flag') or str(verification.get('suspension_until') or '') > _now()
                or cand.get('status') != 'confirmed'):
            stale_injected.append(f'{exp_id}:{",".join(requests[-3:])}')
    checks.append(_check(
        'P7-2', '已失效证据继续参与注入', 'error' if stale_injected else 'good',
        f'{len(stale_injected)} 条失效经验仍被注入' if stale_injected else '未发现失效注入',
        '按注入请求回溯候选状态与悬置/复核标记。' if stale_injected else '已注入候选均为确认态且未悬置。',
        stale_injected, '召回与注入 → 打开对应请求，撤销该经验确认或等待复核' if stale_injected else '',
    ))

    wrong_role = [str(row.get('event_id') or '') for row in feedback
                  if row.get('role') and str(row.get('role')) != role_dir.name]
    checks.append(_check(
        'P7-3', '跨角色读取/写入', 'error' if wrong_role else 'good',
        f'{len(wrong_role)} 条反馈属于其他角色' if wrong_role else '角色隔离正常',
        '反馈账本 role 字段与当前角色目录核对。' if wrong_role else '反馈账本只包含当前角色。',
        wrong_role, '检查 data/<role>/experience-feedback.jsonl 的写入方' if wrong_role else '',
    ))

    seen_ids, dupes, broken = set(), [], []
    for row in feedback:
        event_id = str(row.get('event_id') or '')
        if not event_id:
            broken.append('missing-event-id')
            continue
        if event_id in seen_ids:
            dupes.append(event_id)
        seen_ids.add(event_id)
        target = str(row.get('removed_event_id') or '')
        if target and target not in {str(item.get('event_id') or '') for item in feedback}:
            broken.append(f'{event_id}->{target}')
    integrity_bad = dupes or broken or errors
    checks.append(_check(
        'P7-4', '反馈账本重复、断链与写入失败', 'error' if integrity_bad else 'good',
        f'重复 {len(dupes)} / 断链 {len(broken)} / 写失败 {len(errors)}' if integrity_bad else '账本完整',
        '按 event_id、removed_event_id 与失败日志核对。' if integrity_bad else '无重复、无断链、无写入失败记录。',
        [*dupes[:4], *broken[:4], *(str(row.get('action') or '') for row in errors[:4])],
        '关系与成长 → 反馈记录，或检查磁盘权限/剩余空间' if integrity_bad else '',
    ))

    now_dt = datetime.now(timezone.utc)
    pending = []
    for row in feedback:
        if row.get('event_type') not in ('pending_delivery', 'trial_started'):
            continue
        key = (row.get('request_id'), row.get('exp_id'))
        done = any(item.get('request_id') == key[0] and item.get('exp_id') == key[1]
                   and item.get('event_type') in ('delivery_sent', 'delivery_cancelled', 'trial_delivered', 'trial_cancelled')
                   for item in feedback)
        if done:
            continue
        at = str(row.get('at') or '')
        try:
            stamp = datetime.fromisoformat(at.replace('Z', '+00:00'))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            if (now_dt - stamp).total_seconds() > 600:
                pending.append(f'{key[0] or "?"}:{key[1] or "?"}')
        except ValueError:
            pending.append(f'{key[0] or "?"}:{key[1] or "?"}')
    checks.append(_check(
        'P7-5', 'pending 状态异常超时', 'warn' if pending else 'good',
        f'{len(pending)} 条 pending 超过 10 分钟' if pending else 'pending 状态正常',
        '超过送达协调阈值的 pending_delivery/trial_started。' if pending else '没有超时未结算的 pending。',
        pending, '运行一次巩固/协调，或打开对应请求核对送达事实' if pending else '',
    ))

    review = [str(row.get('id') or '') for row in candidates
              if (isinstance(row.get('verification'), dict)
                  and (row['verification'].get('review_flag')
                       or int(row['verification'].get('consecutive_negatives') or 0) >= 2))]
    checks.append(_check(
        'P7-6', '连续负面结果与待复核经验', 'warn' if review else 'good',
        f'{len(review)} 条经验待复核' if review else '无待复核经验',
        '连续负面或已标记复核的经验。' if review else '没有连续负面或待复核标记。',
        review, '关系与成长 → 查看该经验的负反馈与修订记录' if review else '',
    ))

    spent = 0.0
    for row in _read_jsonl(role_dir.parent / 'costs.jsonl', 5000):
        label = ' '.join(str(row.get(key) or '') for key in ('category', 'purpose', 'kind', 'id'))
        if 'p7' in label.lower() or 'experience' in label.lower() or '经验' in label:
            try:
                spent += float(row.get('amount') if row.get('amount') is not None else row.get('cost_cny') or 0)
            except (TypeError, ValueError):
                pass
    cap = 0.0
    try:
        cap = float(settings.get('semantic_gate_daily_budget_cny') or 0.0)
    except (TypeError, ValueError):
        cap = 0.0
    over = spent > cap + 1e-9 if cap > 0 else False
    checks.append(_check(
        'P7-7', '费用与预算越界', 'error' if over else 'good',
        f'P7 费用 ¥{spent:.4f} 超过日额度 ¥{cap:.4f}' if over else 'P7 费用在边界内',
        '按成本账本中 P7/经验灰区复核分类汇总。' if over else f'当前 P7 费用 ¥{spent:.4f} / 日额度 ¥{cap:.4f}。',
        [f'spent={spent:.6f}', f'cap={cap:.6f}'], '费用管理 → 调低/关闭灰区复核' if over else '',
    ))

    sent = [row for row in context if row.get('sent') is not False]
    injected_turns = sum(1 for row in sent
                         if (row.get('p7_experience_hints') or {}).get('status') in ('injected', 'trial_only'))
    rate = (injected_turns / len(sent)) if sent else 0.0
    false_trigger = len(sent) >= 20 and rate > 0.9
    checks.append(_check(
        'P7-8', '异常误触率', 'warn' if false_trigger else 'good',
        f'{rate * 100:.0f}% 的请求触发 P7' if false_trigger else '触发率正常',
        '以真实发送请求中的 P7 注入比例作为误触代理指标。' if sent else '尚无可统计的真实请求。',
        [f'{injected_turns}/{len(sent)}'], '记忆监控 → 关闭/收窄 P7 或检查匹配阈值' if false_trigger else '',
    ))

    revisions = set()
    for row in feedback:
        if row.get('schema_version'):
            revisions.add(str(row.get('schema_version')))
    config_rev = settings.get('_revision')
    generation_bad = (bool(settings) and (type(config_rev) is not int or config_rev < 1)) or len(revisions) > 1
    marker = _read_json(role_dir / 'p7-backup-generation.json')
    if marker and type(config_rev) is int and marker.get('config_revision') not in (None, config_rev):
        generation_bad = True
    checks.append(_check(
        'P7-9', '备份 generation 不一致', 'warn' if generation_bad else 'good',
        'P7 配置/账本 generation 不一致' if generation_bad else 'P7 备份 generation 一致',
        '配置 revision、反馈 schema 与备份 marker 交叉核对。' if generation_bad else '配置 revision 有效，账本 schema 单一。',
        [f'config_revision={config_rev}', *(f'schema={item}' for item in sorted(revisions)),
         *( [f"marker={marker.get('config_revision')}"] if marker else [])],
        '备份恢复后重新保存一次 P7 配置，或检查 bundle' if generation_bad else '',
    ))
    warnings = sum(1 for row in checks if row['severity'] in ('warn', 'error'))
    return {'checked': len(checks), 'items': checks, 'warnings': warnings}
