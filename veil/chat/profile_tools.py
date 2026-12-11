"""Dispatch Peter's profile tools and ask for one-time approval before changing the user's own text.

The core preview releases the storage lock before this module waits for an answer; the core
re-checks the section fingerprint under the lock before it commits.
"""
from veil.core.agent_types import UserError
from veil.tools import approvals


def execute(chat, call, *, autonomy, request_id, tool_call_id):
    name = call.function.name
    try:
        args = chat.tool_arguments(call.function.arguments)
    except ValueError:
        return 'arguments must be an object.', '被拒绝', name
    operation_id = f'{request_id}:{tool_call_id}' if tool_call_id else None
    if name == 'profile_manifest':
        return chat.profile.invoke('profile_manifest', args if isinstance(args, dict) else {})
    if not isinstance(args, dict):
        return 'arguments must be an object.', '被拒绝', name
    if name == 'ongoing_update':
        return _ongoing(chat, args, autonomy, operation_id)
    return _edit(chat, args, autonomy)


def _edit(chat, args, autonomy):
    preview = chat.profile.preview_edit(args)
    if not preview.get('ok'):
        return preview.get('message', 'Nothing was changed.'), '被拒绝', 'profile_edit'
    approved = False
    if preview.get('needs_approval'):
        if autonomy or getattr(chat, 'approval', None) is None:
            return (preview.get('approval_message') or
                    'Nothing changed; night maintenance does not rewrite the user\'s text.'), '被拒绝', 'profile_edit'
        prompt = '\n'.join(part for part in (
            preview.get('approval_prompt') or '',
            preview.get('diff') or '',
            'Allow this one change? y/N') if part)
        try:
            approvals.authorize_now(
                chat.approval, kind='action',
                summary=(preview.get('summary') or 'Profile edit')[:200],
                scope={'op': 'profile_edit', 'section': args.get('section'),
                       'change': (preview.get('base') or {}).get('fingerprint', '')},
                prompt=prompt,
                should_stop=lambda: bool(getattr(chat, 'user_stop', None) and chat.user_stop.is_set()))
        except approvals.ApprovalDenied:
            return 'Nothing changed: the user did not approve replacing her text.', '被拒绝', 'profile_edit'
        except UserError as exc:
            return str(exc), '被拒绝', 'profile_edit'
        approved = True
    return chat.profile.apply_edit(args, preview.get('base') or {}, allow_protected=approved)


def _ongoing(chat, args, autonomy, operation_id):
    preview = chat.profile.preview_ongoing(args)
    if not preview.get('ok'):
        return preview.get('message', 'Nothing was changed.'), '被拒绝', 'ongoing_update'
    approved = False
    if preview.get('needs_approval'):
        if autonomy or getattr(chat, 'approval', None) is None:
            return (preview.get('approval_message') or
                    'Nothing changed; night maintenance does not rewrite the user\'s text.'), '被拒绝', 'ongoing_update'
        prompt = '\n'.join(part for part in (
            preview.get('approval_prompt') or '', preview.get('diff') or '',
            'Allow this one change? y/N') if part)
        try:
            approvals.authorize_now(
                chat.approval, kind='action',
                summary=(preview.get('summary') or 'Ongoing edit')[:200],
                scope={'op': 'ongoing_update', 'section': 'ongoing',
                       'change': (preview.get('base') or {}).get('fingerprint', '')},
                prompt=prompt,
                should_stop=lambda: bool(getattr(chat, 'user_stop', None) and chat.user_stop.is_set()))
        except approvals.ApprovalDenied:
            return 'Nothing changed: the user did not approve changing her text.', '被拒绝', 'ongoing_update'
        except UserError as exc:
            return str(exc), '被拒绝', 'ongoing_update'
        approved = True
    base = preview.get('base') or {}
    return chat.profile.invoke(
        'ongoing_update', args, operation_id=operation_id, allow_protected=approved,
        expected_updated_at=base.get('updated_at'), expected_fingerprint=base.get('fingerprint'))
