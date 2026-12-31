"""Chat message lifecycle: edit, recall, delete, and private note attachment."""
import sqlite3
from contextlib import nullcontext
from datetime import datetime, timezone

from veil.chat.processing import (
    PROCESSING_LOG,
    _is_voice_row,
    _parse_iso,
    answers,
    chat_event,
    chat_rows,
    current_assistant_reply,
    is_replaced_reply,
    processing_records,
    receipt_digest,
    replaceable_reply,
)
from veil.core.agent_types import (
    UserError,
    character_chat_text,
    external_chat_source,
    identity_text,
    is_shared_chat_message,
    message_id_for,
    now,
    whisper_payload,
)


class MessageNotFound(UserError):
    pass


class RecallRejected(UserError):
    pass


def is_private_note_reply(chat, row):
    is_card = row.get('role') == 'assistant' and row.get('virtual_card') and not row.get('recalled')
    return (replaceable_reply(row) or is_card) and not is_replaced_reply(chat, row)


def private_note_replies(chat):
    return [r for r in chat.store.read_incremental(chat.path)
            if ('heart_note' in r or r.get('heart_idea') or r.get('heart_followup'))
            and (is_private_note_reply(chat, r) or (r.get('role') == 'user' and r.get('heart_followup') and is_shared_chat_message(r)))]


def private_note_sources(chat, replies=None):
    rows = private_note_replies(chat) if replies is None else replies
    sources = set()
    for row in rows:
        for note in (row, row.get('heart_followup') or {}):
            if note.get('thought_source'):
                sources.add(note['thought_source'])
            elif not row.get('virtual_card') and note.get('heart_idea'):
                sources.add(note.get('request_id') or row.get('request_id'))
    return sources


def attach_private_note(chat, request_id, message_ids, note):
    if chat.turn.autonomy and chat.outbox.attach_note(request_id, note):
        return True
    target = None
    with chat.store.mutex:
        rows = chat.store.read_incremental(chat.path)
        for idx in range(len(rows) - 1, -1, -1):
            row = rows[idx]
            same_request = row.get('request_id') == request_id
            if same_request and is_private_note_reply(chat, row):
                if message_ids and row.get('input_message_ids') and message_ids[-1] not in row['input_message_ids']:
                    continue
                chat.store.update_record(chat.path, idx, {'heart_followup': note})
                target = row
                break
            if row.get('role') == 'user' and is_shared_chat_message(row):
                current = row.get('message_id') == message_ids[-1] if message_ids else same_request
                if current and (chat.turn.ending == 'silent' or chat.turn.answered):
                    chat.store.update_record(chat.path, idx, {'heart_followup': {**note, 'request_id': request_id}})
                    return True
    if target is not None and callable(cb := getattr(chat, 'interaction_updated', None)):
        has_heart = bool(note.get('heart_note') or target.get('heart_note') or target.get('heart_idea'))
        cb({'kind': 'heart', 'message_id': target.get('message_id'), 'has_heart': has_heart})
    return target is not None


def message_record(chat, message_id, *, archive=False):
    if not archive and message_id not in {r.get('message_id') for r in chat.history_events}:
        raise MessageNotFound('这条消息不在当前对话中，请重新打开菜单后再试。')
    if match := next(((i, chat_event(row)) for i, row in enumerate(chat.store.read_incremental(chat.path))
                      if not row.get('deleted') and message_id_for(row) == message_id), None):
        return match
    raise MessageNotFound('找不到这条消息，请重新打开菜单后再试。')


def _change_messages(chat, selected, save):
    # The role lock precedes the store mutex. Verify the positions again under both before writing.
    rows = [row for _, row in selected]
    saved = False

    def save_chat():
        nonlocal saved
        with chat.store.mutex:
            current = chat.store.read_incremental(chat.path)
            for i, row in selected:
                if i >= len(current) or chat_event(current[i]) != row:
                    raise RecallRejected('这条消息已变化，请刷新后重试。')
            retire_submissions(chat, rows)
            save()
            saved = True

    changed = False
    sync_error = None
    event_memory = getattr(getattr(chat, 'memory', None), 'event_memory', None)
    if event_memory and (events := event_memory()):
        try:
            # The Brain transaction already owns the same role lock as the profile.
            changed = events.retire_chat_drafts({message_id_for(row) for row in rows}, save_chat=save_chat)
        except (OSError, sqlite3.Error, UserError) as exc:
            if not saved:
                if isinstance(exc, sqlite3.Error):
                    raise UserError('消息和记忆未能同步保存，请刷新后重试。') from exc
                raise
            sync_error = exc
    else:
        with chat.profile.lock if getattr(chat, 'profile', None) else nullcontext():
            save_chat()
    chat.history, chat.rounds = chat.recent()
    _recheck_evidence(chat, rows, changed)
    if sync_error:
        raise UserError('消息已更新，但记忆同步失败。请重新打开以复核，不必重复操作。') from sync_error


def retire_changed_sources(chat, *, replaced):
    try:
        event_memory = getattr(getattr(chat, "memory", None), "event_memory", None)
        events = event_memory and event_memory()
        if events and chat.memory.chat_draft_ids(replaced) and events.retire_chat_drafts(replaced):
            _recheck_evidence(chat, (), True)
        chat.pending_replacements.difference_update(replaced)
    except (OSError, sqlite3.Error, UserError):
        chat.pending_replacements.update(replaced)
        chat.output('消息已更新，自动整理的经历未能同步。请保留现有数据并检查。')


def _recheck_evidence(chat, rows, changed):
    users = [r for r in rows if r.get('role') == 'user']
    if users and (checkpoint := getattr(chat, 'investigation', None)):
        try:
            checkpoint.forget_request_goals({r['request_id'] for r in users if r.get('request_id')})
        except (OSError, UserError):
            chat.output('消息已更新，任务检查点清理失败。请保留现有数据并检查。')
    if (users or changed) and (profile := getattr(chat, 'profile', None)):
        try:
            profile.reverify_relationship_evidence()
        except (OSError, sqlite3.Error, UserError):
            chat.output('消息已更新，关系证据复核失败。请保留现有数据并检查。')


def local_text_submission(row):
    return row.get('content') and not row.get('media') and not external_chat_source(row.get('source'))


def retire_submissions(chat, rows=(), *, voice_draft=None, unsent_id=None):
    # A retry must match the original submission, even after the payload has gone.
    users = {r['message_id']: r for r in rows if r.get('role') == 'user'}
    if not users and not voice_draft and not unsent_id:
        return
    if any(_is_voice_row(r) for r in users.values()):
        # Older listening receipts copied the transcript into the processing log.
        stale = [i for i, r in enumerate(processing_records(chat)) if (e := r.get('interaction'))
                 and e.get('message_id') in users and 'transcript_excerpt' in e]
        if stale:
            def redact(_, row):
                row['interaction'].pop('transcript_excerpt')
                return row
            chat.store.rewrite_records(f'{chat.cfg.id}/{PROCESSING_LOG}', stale, redact)
    path = f'{chat.cfg.id}/incoming-submissions.jsonl'
    journal = chat.store.read_incremental(path)
    if voice_draft:
        users = {r['message_id']: r for r in journal if (r.get('media') or {}).get('id') == voice_draft}
    if unsent_id:
        row = next((r for r in reversed(journal) if r.get('message_id') == unsent_id and r.get('state') == 'received'), None)
        if not row or not local_text_submission(row):
            raise UserError('找不到这条未发送的消息。')
        users[unsent_id] = row
    indexes, last = [], {}
    for i, event in enumerate(journal):
        if (mid := event.get('message_id')) not in users:
            continue
        indexes.append(i)
        last[mid] = i
        # A rejected bubble owns its receipt even if the journal still contains a failed attempt.
        if not users[mid].get('delivery_rejected') and (event.get('state') == 'received' or event.get('submission_digest')):
            users[mid] = event
    retained = {}
    for mid, row in users.items():
        if voice_draft or unsent_id:
            state = 'failed' if voice_draft else 'cancelled'
        else:
            state = 'rejected' if row.get('delivery_rejected') else 'committed'
        digest = receipt_digest(row).hex()
        if mid in last:
            retained[last[mid]] = {'message_id': mid, 'state': state, 'time': row.get('time'), 'submission_digest': digest,
                                   **({'media': {'kind': 'voice'}} if voice_draft else {})}
        else:
            chat.record_incoming_state([mid], state, submission_digest=digest)
    if indexes:
        chat.store.rewrite_records(path, indexes, lambda i, _: retained.get(i))
    return list(users.values())


def delete_messages(chat, message_ids):
    if (
        not isinstance(message_ids, list) or not message_ids
        or any(not isinstance(m, str) for m in message_ids) or len(set(message_ids)) != len(message_ids)
    ):
        raise UserError('请选择有效的消息。')
    rows, req = chat_rows(chat), set(message_ids)
    selected = [(i, r) for i, r in enumerate(rows) if r['message_id'] in req]
    if len(selected) != len(message_ids):
        raise UserError('所选消息不在当前对话中，请刷新后重试。')
    if any(r.get('role') not in ('user', 'assistant') for _, r in selected):
        raise UserError('这类消息不能删除。')
    def remove():
        chat.store.remove_records(chat.path, [i for i, _ in selected], preserve_before=chat.session_start)

    _change_messages(chat, selected, remove)
    return [row for _, row in selected]


def edit_message(chat, message_id, content, previous_content=None):
    idx, row = message_record(chat, message_id, archive=True)
    if row.get('role') not in ('user', 'assistant') or row.get('recalled'):
        raise UserError('这条消息不能编辑。')
    if row.get('virtual_card') or row.get('virtual_card_event'):
        raise UserError('虚拟卡片不能编辑。')
    if not isinstance(content, str) or not content.strip() or len(content) > 12000:
        raise UserError('消息内容不能为空或超过 12,000 个字符。')
    if row.get('media'):
        raise UserError('图片和语音消息不能编辑。')
    content = content.strip()
    card = whisper_payload(content)
    if (card and card['secret'] is None) or (not card and whisper_payload(row['content'])):
        raise UserError('悄悄话格式无效，未保存修改。')
    if content == row['content']:
        return row
    if previous_content is not None and row['content'] != previous_content:
        raise UserError('消息已在另一端修改，请重新打开核对。')
    changes = {'message_id': message_id, 'content': content, 'edited_at': now()}
    _change_messages(chat, [(idx, row)], lambda: chat.store.update_record(chat.path, idx, changes))
    return {**row, **changes}


def check_recallable(chat, message_id, role='user'):
    try:
        idx, row = message_record(chat, message_id, archive=role == "user")
    except MessageNotFound as exc:
        rid = chat.turn.request_id
        current = next(
            ((i, r) for i, r in enumerate(chat_rows(chat))
             if r.get('message_id') == message_id and r.get('request_id') == rid),
            None,
        ) if role == 'assistant' and rid else None
        if current is None:
            raise RecallRejected(str(exc)) from exc
        idx, row = current
    if row.get('role') != role or role not in ('user', 'assistant') or row.get('recalled'):
        raise RecallRejected('这条消息不能撤回。')
    if (dt := _parse_iso(row.get('time'))) is None:
        raise RecallRejected('这条消息的发送时间无法确认，不能撤回。')
    if not 0 <= datetime.now(timezone.utc).timestamp() - dt.timestamp() <= 120:
        raise RecallRejected('消息只能在发送后两分钟内撤回。')
    if role == 'user' and any(answers(e, row) for e in chat_rows(chat)):
        raise RecallRejected(identity_text('{character_name} 已经处理了这条消息，不能再撤回。', chat.cfg))
    return idx, row


def recall_message(chat, message_id, role='user'):
    _, row = check_recallable(chat, message_id, role)
    if role == 'assistant' and is_replaced_reply(chat, row):
        raise RecallRejected('This reply is being replaced, not withdrawn.')
    if row.get('source') == 'qq':
        if role != 'assistant':
            raise RecallRejected('请在原 QQ 会话撤回自己发到 QQ 的消息。')
        if (bridge := chat.mcp_services.channel('qq')) is None:
            raise RecallRejected('原 QQ 账号未连接。')
        try:
            bridge.withdraw_main(message_id, row.get('qq_message_id'))
        except (OSError, ValueError, UserError) as exc:
            raise RecallRejected(f'QQ 撤回未确认：{exc}') from exc
    return finish_message_recall(chat, message_id, role, qq_message_id=row.get('qq_message_id')) or row


def finish_message_recall(chat, message_id, role, *, qq_message_id=None):
    original = next(((i, r) for i, r in enumerate(chat_rows(chat))
                     if r.get('message_id') == message_id and r.get('role') == role and not r.get('recalled')
                     and (qq_message_id is None or (r.get('source') == 'qq' and r.get('qq_message_id') == qq_message_id))), None)
    if not original:
        return None
    changes = {
        'message_id': message_id, 'content': '[Message recalled]', 'recalled': True, 'media': None,
        'attachments': [], 'capture_source': None, 'virtual_card': None, 'virtual_card_event': None, 'reply_to': None,
    }
    _change_messages(chat, [original], lambda: chat.store.update_record(chat.path, original[0], changes))
    for sent in chat.turn.sent_messages:
        if sent['message_id'] == message_id:
            sent['recalled'] = True
    return original[1]


def publish_own_recall(chat, row):
    if callable(cb := getattr(chat, 'message_recalled', None)):
        cb(row)


def recall_context(chat):
    now_ts = datetime.now(timezone.utc).timestamp()
    cands = [r for r in reversed(chat.model_history_events)
             if current_assistant_reply(chat, r)
             and (dt := _parse_iso(r.get('time'))) is not None and 0 <= now_ts - dt.timestamp() <= 120]
    if not cands:
        return None
    lines = '\n'.join(
        f"- message_id={r['message_id']}: {character_chat_text(r['content'], r['message_id'])[:300]}"
        for r in cands)
    return 'Internal recall candidates for unsend. Keep IDs out of chat.\n' + lines
