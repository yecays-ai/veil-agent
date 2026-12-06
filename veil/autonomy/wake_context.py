"""Wake facts and deferred-approval flow, kept out of the autonomy timer core (B1 2.2)."""
from datetime import datetime
from decimal import Decimal
import os

from veil.core.agent_types import UserError, not_asked
from veil.core.budget import MAX_RUN_BUDGET_REQUEST


def situation(controller, wake_reason=None):
    """Structured, program-maintained wake state for leisure gating and association (P6-S6-2)."""
    from veil.autonomy.autonomy import _short_context_value, activity_view
    stamp = datetime.now().astimezone()
    task = controller.chat.long_tasks.read()
    active_task = (task if task and task.get('status') != 'completed'
                   and not controller._task_is_stale(task, stamp) else None)
    previous = activity_view(controller.rows[-1]) if controller.rows else None
    prev_unconfirmed = (
        sum(1 for item in (previous.get('tools') or [])
            if isinstance(item, dict) and item.get('state') == '结果未确认')
        if previous else 0
    )
    work_cp = getattr(controller.chat, 'work_checkpoint', None)
    inv_cp = getattr(controller.chat, 'investigation', None)
    has_work_cp = False
    has_inv_cp = False
    checkpoint_probe_failed = False
    try:
        if work_cp is not None and hasattr(work_cp, 'read'):
            cp_data = work_cp.read()
            has_work_cp = bool(isinstance(cp_data, dict) and cp_data.get('status') in ('open', 'active'))
    except Exception:
        # Fail closed: unknown checkpoint state must never be treated as idle leisure.
        has_work_cp = True
        checkpoint_probe_failed = True
    try:
        if inv_cp is not None and hasattr(inv_cp, 'read'):
            inv_data = inv_cp.read()
            has_inv_cp = bool(isinstance(inv_data, dict)
                              and inv_data.get('status') in ('active', 'interrupted', 'open'))
    except Exception:
        has_inv_cp = True
        checkpoint_probe_failed = True
    thoughts = getattr(controller.chat, 'thoughts', None)
    thought_preview = ''
    if thoughts is not None:
        try:
            rows = thoughts._read()
            active_thoughts = [item.get('text', '') for item in rows
                               if isinstance(item, dict) and item.get('state') in ('kept', 'passing')
                               and item.get('text')]
            thought_preview = ' ; '.join(active_thoughts[-3:])[:240]
        except Exception:
            thought_preview = ''
    life_preview = ''
    try:
        from veil.life.life_state import state_text
        life_preview = (state_text(life_rows=controller.chat.life_records.read(),
                                   today=stamp.date().isoformat(),
                                   moods=controller.chat.life_records.moods()) or '')[:240]
    except Exception:
        life_preview = ''
    return {
        'wake_kind': ('user_notice' if getattr(controller, '_wake_kind_for_run', None) == 'user_notice'
                      else 'scheduled' if wake_reason else 'autonomy'),
        'scheduled_reason': wake_reason or '',
        'has_active_long_task': bool(active_task),
        'long_task_status': str((active_task or {}).get('status') or ''),
        'long_task_title': str((active_task or {}).get('title') or '')[:120],
        'has_pending_action': bool((active_task or {}).get('pending_action')),
        'has_work_checkpoint': has_work_cp,
        'has_investigation_checkpoint': has_inv_cp,
        'checkpoint_probe_failed': checkpoint_probe_failed,
        'previous_result': str((previous or {}).get('result') or ''),
        'previous_unconfirmed_tools': prev_unconfirmed,
        'previous_focus': _short_context_value((previous or {}).get('current_focus'), 120) if previous else '',
        'previous_next_step': _short_context_value((previous or {}).get('next_step'), 120) if previous else '',
        'has_thoughts': bool(thought_preview),
        'thought_preview': thought_preview,
        'has_life_state': bool(life_preview),
        'life_preview': life_preview,
    }


def threads_text(controller):
    """Ticket 389: what actually happened across several wakes; facts only, never a request to continue."""
    from veil import prompts
    from veil.autonomy.autonomy import thread_lines
    if not controller.chat.cfg.autonomy.get('threads', True) or len(controller.rows) < 2:
        return ''
    lines, omitted = thread_lines(controller.rows)
    if not lines:
        return ''
    more = f'\n({omitted} more thread(s) are in autonomy_history.)' if omitted else ''
    return (prompts.text('autonomy.threads.frame') + '\n'
            + '\n'.join(lines) + more + '\n')


def reads_text(controller):
    """Ticket 389: files already read that have not changed; live state still needs checking."""
    from veil import prompts
    from veil.autonomy.autonomy import unchanged_read_lines
    if not controller.chat.cfg.autonomy.get('threads', True) or not controller.rows:
        return ''
    files = getattr(controller.chat.tools, 'files', controller.chat.tools)
    workspace = getattr(files, 'workspace', None)
    if not isinstance(workspace, (str, os.PathLike)):
        return ''
    try:
        tool_rows = controller.chat.store.read_tail(f'{controller.chat.cfg.id}/tools.jsonl', 3000)
    except (OSError, UserError, ValueError):
        tool_rows = []
    lines = unchanged_read_lines(controller.rows, tool_rows, workspace, controller.chat.canonical_tool_name)
    if not lines:
        return ''
    return (prompts.text('autonomy.reads.frame') + '\n' + '\n'.join(lines) + '\n')


def capture_approval(controller, prompt):
    """Autonomy never asks Lan live; keep one deferred action she can decide later."""
    approvals = getattr(controller.chat, 'pending_approvals', None)
    try:
        if approvals is not None and approvals.use_action_grant(prompt):
            return 'y'  # Lan approved exactly this deferred action once.
    except UserError:
        pass
    try:
        if approvals is not None:
            approvals.add(prompt, controller.chat.autonomy_run_id, kind='action')
    except UserError:
        pass
    return not_asked(prompt)


def request_budget_approval(controller):
    """One concrete budget request for the next matching activity; the same gap asks once."""
    approvals = getattr(controller.chat, 'pending_approvals', None)
    if approvals is None:
        return
    try:
        if approvals.pending_for('budget', 'autonomy') is not None:
            return
        budget = controller.activity.wake_budget(controller.chat.cfg, controller.chat.budget)
        activity_left = Decimal(str(budget['remaining_cny']))
        day_left, month_left = controller.chat.budget.headroom()
        allocated = Decimal(str(getattr(controller.chat, 'autonomy_run_budget', 0) or 0))
        needed = max(allocated, Decimal('0.01'))
        available = min(activity_left, day_left, month_left)
        gap = max(needed - available, Decimal('0.01')).quantize(Decimal('0.01'))
        if gap > MAX_RUN_BUDGET_REQUEST:
            gap = MAX_RUN_BUDGET_REQUEST
        amount = str(gap)
        prompt = (f'自主活动预算不足：这次活动约需 ¥{needed.quantize(Decimal("0.01"))}，'
                  f'现在可用 ¥{available.quantize(Decimal("0.01"))}。'
                  f'同意给下一次自主活动一次性 ¥{amount} 的额度吗？')
        approvals.add(prompt, controller.chat.autonomy_run_id, kind='budget',
                      amount_cny=amount, target={'activity': 'autonomy'},
                      dedupe_key=f'autonomy-budget-{datetime.now().astimezone().date().isoformat()}-{amount}')
    except (UserError, ArithmeticError, ValueError):
        pass
