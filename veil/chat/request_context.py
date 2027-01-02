"""Unified per-turn request context: assemble, calibrate, fit, and append tool results."""
import json
import math
import re
from bisect import bisect_left
from dataclasses import replace
from datetime import datetime

from veil import interaction, prompts
from veil.brain.recall.recall_budget import (
    protected_recent_tokens,
    reading_tools,
    tokens_for,
)
from veil.brain.recent_experiences import heart_context, recent_experience_context
from veil.brain.relationship_base import build as build_relationship_base
from veil.brain.relationship_base import message as relationship_message
from veil.chat import followup_context, followups, message_actions, processing
from veil.chat.attachment_utils import (
    MEDIA_ID_PATTERN,
    printer_original_parts,
    register_tool_captures,
)
from veil.chat.chat_search import project_search_history
from veil.chat.message_media import degrade_oldest_media
from veil.chat.turn import activity_status, turn_output
from veil.core.agent_types import (
    CHAT_MODEL_SLOT,
    HISTORY_CLOCK_PREFIX,
    MESSAGE_ID_RE,
    QQ_CHANNEL_TAG,
    ChatOutput,
    SubagentResult,
    TooLong,
    TruncatedToolResult,
    UserError,
    character_chat_batch_text,
    character_chat_text,
    external_chat_source,
    identity_names,
    identity_text,
    is_shared_chat_message,
)
from veil.core.facts import (
    MIN_PLAUSIBLE_USAGE_RATIO,
    MIN_TOKEN_CALIBRATION_BYTES,
    conservative_token_ratio,
    estimate_message_tokens,
    estimate_request_tokens,
    image_tokens_for_provider,
    request_schema_bytes,
    requires_user_wake_after_system,
    usage_status_for,
    wrap_untrusted_tool_data,
)
from veil.life import virtual_cards
from veil.life.life_state import (
    MAX_FINISHED,
    _time,
    local_time_label,
    state_brief,
    time_separator,
)
from veil.persona.background import background_context, message_text
from veil.persona.persona_versions import read_response_directive, sync_persona
from veil.prompts import fill
from veil.tools.job_control import retained_output_hint
from veil.tools.tool_activity import (
    PRIVATE_PRINT_TOOLS,
    recent_tool_facts_context,
    unverified_autonomous_actions,
)

PRINT_PROOF_OMITTED = 'The printer proof image was not delivered. Request a new preview before printing.'
PRIVATE_HEART_PREFIX = 'Where I left off emotionally:'
PRIVATE_THOUGHTS_PREFIX = 'Private thoughts (unshared ideas noted earlier; optional to revisit):'
OMITTED_RESULT = 'Tool result exceeded this request input limit and was omitted.'
OMITTED_SUCCESS = 'The tool succeeded, but its result was omitted. ' + OMITTED_RESULT
IMAGE_OMITTED_RESULT = 'Image not sent; the model has not seen it.'
_UNTRUSTED_END = re.compile(r'</(untrusted_[a-z][a-z0-9_]*)>\s*$')
RAW_DSML_TOOL_CALL = re.compile(r'<\s*[|｜]+\s*DSML\s*[|｜]+\s*(?:tool_calls?|function_calls?|invoke|calls)\b', re.I)
RAW_SEND_MESSAGE_TEXT_CALL = re.compile(r'(?<![A-Za-z0-9_])(?:bubble_up|send_message)\s*[（(]\s*(?:参数\s*[:：]\s*)?[A-Za-z_][A-Za-z0-9_]*\s*[:：=]', re.I)
RAW_MESSAGE_BATCH = re.compile(r'\A(?=[\s\S]*\[\s*message\s+1\s*\])(?=[\s\S]*\[\s*message\s+2\s*\])(?=[\s\S]*\bdone\s*[:：=]\s*(?:true|false)\b)', re.I)


def _clip_tool_text(text, end, notice):
    if page := getattr(text, 'file_page', None):
        start, stop, offset, version = page
        end = min(end, stop)
        notice += f' [version={version}; continue with offset={offset + max(0, end - start)}]'
        if end < start:
            return notice
        closing = text[text.rindex('\n'):] if start else ''
        clipped = TruncatedToolResult(text[:end] + notice + closing)
        clipped.file_page = (start, end, offset, version)
        return clipped
    if page := getattr(text, 'recall_page', None):
        # Use the tool's own boundaries. Body text can contain arbitrary IDs.
        for start, header_end, offset in page:
            if end < header_end:
                if not start:
                    return notice
                return text[:min(end, start)].rstrip() + notice + f'\nnext_offset: {offset}'
        body_end, more = text.recall_tail
        return text[:min(end, body_end)] + notice + more
    if clip := getattr(text, 'clip_page', None):
        return clip(end)
    prefix, closing = text[:end], _UNTRUSTED_END.search(text)
    if closing and f'<{closing[1]}>' in prefix and end < closing.end():
        return f'{prefix[:closing.start()]}{notice}\n{closing.group().strip()}'
    return prefix + notice


def shorten_tool_results(messages, hints=None, protected=None, *, preview=600):
    """Shorten oldest results one at a time so callers can stop as soon as the request fits."""
    for msg in messages:
        content = msg.get('content')
        if protected is msg or msg.get('role') != 'tool' or not isinstance(content, str):
            continue
        # Always cut from the original page to keep its ID boundaries.
        hint, source = (hints or {}).get(id(msg), (getattr(content, 'retry_hint', ''), content))
        notice = '\n[这条较早的工具结果已缩短。' + (' ' + hint if hint else '') + ']'
        if not preview and not (hint or getattr(source, 'file_page', None)):
            continue
        shortened = _clip_tool_text(source, preview, notice)
        if len(shortened) >= len(content):
            continue
        msg['content'] = shortened
        yield msg


def project_recent_print(chat, history, events, wrap, labels):
    receipts = [(idx, proof) for idx, row in enumerate(events[:len(history)])
                if row.get('print_receipt') and not row.get('recalled')
                and isinstance(proof := row.get('print_proof_id'), str) and MEDIA_ID_PATTERN.fullmatch(proof)]
    for idx, proof in reversed(receipts[-2:]):
        if not (parts := printer_original_parts(chat, proof, wrap)):
            return
        header = {'type': 'text', 'text': f'[Private print original {proof}; chat history only]'}
        msg = {'role': 'user', 'content': [header, *parts]}
        history.insert(idx, msg)
        labels[id(msg)] = 'private_print_history'


def with_message_source(content, row, sources):
    source = row.get('source')
    prefix = ''
    if source in ('phone', 'desktop', 'qq', 'voice_wake'):
        prefix = '[from desktop voice wake] ' if source == 'voice_wake' else f'[from {source}] '
    if mid := row.get('reply_to'):
        if mid in sources:
            role, preview = sources[mid]
            prefix += f'[Quoted {role} chat:{mid}]\n> ' + preview.replace('\n', '\n> ') + '\n\n'
        else:
            prefix += '[Quoted message unavailable] '
    if not prefix:
        return content
    if isinstance(content, list):
        return [{**content[0], 'text': prefix + content[0]['text']}, *content[1:]]
    return prefix + content if content else prefix.rstrip()


def content_parts(content):
    return content if isinstance(content, list) else [{'type': 'text', 'text': content}]


def user_message_content(chat, text, media, user_events=None):
    events = [row for row in (user_events or []) if isinstance(row, dict)]
    if not events:
        return chat.message_media.content(character_chat_text(text), media, voice_info=chat.voice_info)
    parts = []
    sources = processing.quote_sources(chat, events)
    for row in events:
        content = character_chat_text(row.get('content') or '', row.get('message_id'))
        if isinstance(rm := row.get('media'), dict):
            content = chat.message_media.content(content or ('[图片]' if rm.get('kind') != 'voice' else ''), rm, voice_info=chat.voice_info)
        if content:
            marked = with_message_source(content, row, sources)
            parts.extend(content_parts(marked))
    if len(parts) == 1 and parts[0]['type'] == 'text' and 'voice_id' not in parts[0]:
        return parts[0]['text']
    return parts or text


def accept_steer(chat, item, request_id):
    events = processing.incoming_rows(item.user_events)
    chat.set_reply_route(chat.reply_route_for_user(events[-1]))
    if not chat.turn.autonomy:
        processing.commit_steer(chat, events, request_id, item.complete)
    content = user_message_content(chat, str(item), item.media, events)
    return {'role': 'user', 'content': content}, events


def with_timeline(content, previous, current):
    if _time(current) is None:
        return content
    label = local_time_label(current)
    stamp = '' if previous is not None and local_time_label(previous) == label else f'[{label}] '
    boundary = time_separator(previous, current)
    if not (lead := (boundary + '\n' if boundary else '') + stamp):
        return content
    return [{'type': 'text', 'text': lead.rstrip()}, *content] if isinstance(content, list) else lead + str(content or '')


def autonomy_message_facts(rows, id_for=None):
    facts, seen_runs, last_user, wakes = {}, set(), None, 0
    for row in rows:
        if not is_shared_chat_message(row):
            continue
        when = row.get('time') if isinstance(row.get('time'), str) else ''
        if row.get('role') == 'user':
            last_user, wakes = when or None, 0
        elif row.get('role') == 'assistant' and row.get('autonomy_run_id'):
            run = str(row['autonomy_run_id'])
            if run in seen_runs:
                continue
            seen_runs.add(run)
            if when:
                wakes += 1
            facts[id_for(row) if id_for is not None else row.get('message_id')] = (last_user, wakes)
    return facts


def model_history_messages(chat, events, photo_placeholder, autonomy_facts):
    history, previous = [], None
    # Retain the two neighboring user batches; older pictures remain addressable by chat ID.
    photo_start, batches, in_user = 0, 0, False
    for i in range(len(events) - 1, -1, -1):
        row = events[i]
        if row.get('role') == 'assistant' and row.get('origin') in (None, 'reply'):
            in_user = False
        elif row.get('role') == 'user' and not row.get('recalled') and not in_user:
            batches, in_user = batches + 1, True
            if batches > 2:
                photo_start = i + 1
                break
    sources = processing.quote_sources(chat, events)
    for i, msg in enumerate(events):
        role, content = msg['role'], character_chat_text(msg.get('content') or '', msg.get('message_id'))
        if msg.get('recalled'):
            content = '[Message recalled]'
        else:
            if role == 'user' and isinstance(content, str):
                content = content.removeprefix(QQ_CHANNEL_TAG)
            if msg.get('origin') in ('approval_receipt', 'tool_receipt', 'interaction_activity') or msg.get('notice_kind') == 'interrupted_wake':
                orig = msg.get('private_original')
                label = 'Interaction timeline:' if msg.get('origin') == 'interaction_activity' else 'Chat timeline:'
                content = local_time_label(msg.get('time'), include_seconds=True) + ' · ' + content
                content = wrap_untrusted_tool_data('timeline_receipt', label, content + ('\nPrinted text: ' + orig if orig else '')
                                                       + ('\nDisplay state: ' + msg['screen_state'] if msg.get('screen_state') else ''))
            if role == 'assistant':
                if msg.get('delivery_rejected'):
                    content = '[Not delivered: recipient blocked you] ' + content
                if isinstance(msg.get('media'), dict) and msg['media'].get('mime') == 'audio/mpeg':
                    content = '[voice message] ' + content
                if names := [i['name'] for i in msg.get('attachments') or [] if isinstance(i, dict) and isinstance(i.get('name'), str)]:
                    content = (content + '\n' if content else '') + f'[Sent files: {json.dumps(names, ensure_ascii=False)}]'
                src = msg.get('capture_source')
                parts = (
                    ' | '.join(filter(None, (str(src.get(k) or '').strip() for k in ('summary', 'source'))))
                    if isinstance(src, dict) else ''
                )
                if parts:
                    content = (content + '\n' if content.strip() else '') + '[Shared captured image: ' + parts + ']'
            elif role == 'user' and isinstance(msg.get('media'), dict):
                is_photo = str(msg['media'].get('mime', '')).startswith('image/')
                if is_photo:
                    count = 1 + len(msg['media'].get('album') or [])
                    ref = f'{photo_placeholder} [chat:{msg["message_id"]}]'
                    if count > 1:
                        ref += f' ({count} pictures)'
                    content = ref + ('\n' + content if content != '[图片]' else '')
                try:
                    if not is_photo or i >= photo_start:
                        content = chat.message_media.content(content, msg['media'], historical=True, voice_info=getattr(chat, 'voice_info', None))
                except UserError:
                    kind = msg['media'].get('kind')
                    placeholder = '[Voice recording unavailable]' if kind == 'voice' else '[Video unavailable]' if kind == 'video' else photo_placeholder
                    if is_photo:
                        content += '\n[Original photo unavailable.]'
                    else:
                        content = placeholder + ('\n' + content if content not in ('[图片]', '[视频]', '[PDF]') else '')
            if note := autonomy_message_note(msg, autonomy_facts):
                content += note
            if role == 'user' or msg.get('reply_to'):
                content = with_message_source(content, msg, sources)
        if role != 'assistant':
            content = with_timeline(content, previous, msg.get('time'))
        history.append({'role': role, 'content': content})
        previous = msg.get('time')
    return history


def project_reply_times(history, hist_events, labels):
    # Keep clock metadata out of assistant examples. Positional projections must run first.
    previous = None
    result = []
    for message in history:
        assistant = message['role'] == 'assistant' and bool(message.get('content'))
        event = hist_events.get(id(message))
        if event is not None:
            current = event.get('time')
            if assistant and (stamp := with_timeline('', previous, current)):
                clock = {'role': 'system', 'content': f'{HISTORY_CLOCK_PREFIX}\n{stamp.rstrip()}'}
                labels[id(clock)] = 'history'
                result.append(clock)
            previous = current
        result.append(message)
    return result


def is_private_heart(message):
    return (message.get('role') == 'system' and isinstance(c := message.get('content'), str)
            and c.startswith((PRIVATE_HEART_PREFIX, PRIVATE_THOUGHTS_PREFIX)))


def first_exchange_end(messages, start, stop, role='user'):
    end = start + 1
    while end < stop and messages[end]['role'] != role:
        end += 1
    return end


def fit_messages(messages, history_start, history_count, over_limit, *, cfg, ratio, image_tokens,
                 history_allowance=None, auxiliary_allowance=None, search_evidence=None, auxiliary=None, keep_hearts=False, exchange_role="user"):
    def trim_history(exceeds):
        history = messages[history_start:history_start + history_count]
        for message in history:
            if search_evidence and id(message) in search_evidence:
                message['content'] = search_evidence.pop(id(message))
                return 0
        if degrade_oldest_media(history, cfg):
            return 0
        ends = [i - int(exchange_role == 'assistant' and history[i - 1]['role'] == 'system'
                        and str(history[i - 1].get('content', '')).startswith(HISTORY_CLOCK_PREFIX))
                for i in range(1, len(history)) if history[i]['role'] == exchange_role]
        ends = [end for end in ends if end] + [len(history)]
        if keep_hearts and any(map(is_private_heart, history)):
            end = ends[0]
            messages[history_start:history_start + history_count] = history[end:] + [m for m in history[:end] if is_private_heart(m)]
            return end

        def fits(end):
            del messages[history_start:history_start + end]
            try:
                return not exceeds(end)
            finally:
                messages[history_start:history_start] = history[:end]

        cut = ends[bisect_left(ends, True, hi=len(ends) - 1, key=fits)]
        del messages[history_start:history_start + cut]
        return cut

    if history_allowance is not None:
        above = lambda rem: estimate_message_tokens(messages[history_start:history_start + history_count - rem], ratio, image_tokens) > history_allowance
        while history_count and above(0):
            history_count -= trim_history(above)
    if auxiliary_allowance is not None:
        while auxiliary and estimate_message_tokens(auxiliary, ratio, image_tokens) > auxiliary_allowance:
            auxiliary.pop()
    while (auxiliary or history_count) and over_limit():
        if auxiliary:
            auxiliary.pop()
        else:
            history_count -= trim_history(lambda _: over_limit())
    return history_count


def message_field(message, name):
    if not isinstance(name, str) or not name:
        return None
    if (value := getattr(message, name, None)) is None and isinstance(extra := getattr(message, 'model_extra', None), dict):
        return extra.get(name)
    return value


def reasoning_field_for(provider):
    return field if (field := (provider or {}).get('reasoning_field')) in ('reasoning_content', 'reasoning') else 'reasoning_content'


def copy_reasoning(record, message, field='reasoning_content'):
    for other in ('reasoning_content', 'reasoning'):
        if other != field:
            record.pop(other, None)
    if isinstance(value := message_field(message, field), str) and value:
        record[field] = value
        return value
    return None


def assistant_tool_turn(message, provider):
    record = message.model_dump(exclude_none=True)
    copy_reasoning(record, message, reasoning_field_for(provider))
    return record


def model_tool_result(name, result, state, *, private_browser=False):
    if not isinstance(result, str):
        return result
    if name == 'minime' or isinstance(result, SubagentResult):
        return wrap_untrusted_tool_data('subagent', prompts.text('safety.untrusted_subagent'), result)
    if name in ('shell', 'quest_check'):
        return wrap_untrusted_tool_data('host_output', prompts.text('safety.untrusted_host_output'), result)
    if private_browser:
        return wrap_untrusted_tool_data('browser', prompts.text('safety.untrusted_browser'), result)
    if state not in ('成功', '待确认'):
        return result
    if name.startswith('mcp__'):
        header = prompts.text('safety.untrusted_mcp')
        if state == '待确认':
            header = 'The tool requested confirmation. The action is not confirmed.\n' + header
        return wrap_untrusted_tool_data('mcp', header, result)
    from veil.windows.windows_interaction import WINDOWS_DESKTOP_TOOL_NAMES
    if name in WINDOWS_DESKTOP_TOOL_NAMES:
        return wrap_untrusted_tool_data('windows_desktop', prompts.text('safety.untrusted_windows'), result)
    return result


def raw_tool_call_text_format(content):
    if not isinstance(content, str):
        return None
    if RAW_DSML_TOOL_CALL.search(content):
        return 'dsml'
    if RAW_SEND_MESSAGE_TEXT_CALL.search(content):
        return 'send_message_arguments'
    return 'numbered_message_batch' if RAW_MESSAGE_BATCH.search(content) else None


class TurnContext:
    """Single owner of a turn's message payload, token calibration, fitting, and tool-result budget."""

    def __init__(self, text, *, role, cfg, memory, history, observed_ratio, opening_turn, turn, memory_query, recent=None):
        self.turn = turn
        self.tool_steps, self.resumed_tools = float('inf'), ()
        self.memory, self.opening_turn, self.role = memory, opening_turn, role
        self._recent = recent
        self.current_text, self.skip_recall = str(text), role == 'glance'
        wake = turn.autonomy and isinstance(memory_query, str)
        self.recall_mode = {'wake': True} if wake else {'direct_only': turn.autonomy}
        self.defer_recall = bool(memory and not self.skip_recall and getattr(memory, 'budgets_recall', None) is True)
        if self.defer_recall:
            self.recall_mode['defer'] = True
        query = memory_query if wake or (turn.reply_later_batch and memory_query) else text
        self.recalled_memories = self._recall(query, history)
        self.labels, self.head, self.history, self.auxiliary_context, self.runtime_required = {}, [], [], [], []
        self.messages, self.pending_image_messages, self.pending_receipts = [], [], []
        self.retained_tool_results = {}
        self.history_start = self.history_count = 0
        self.trim_note = None
        self.set_provider(cfg, observed_ratio)

    def bind_tool_loop(self, journal):
        self.journal = journal
        self.history_start, self.history_count = len(self.head), len(self.history)

    def set_provider(self, cfg, ratio):
        self.cfg = cfg
        self.limit = cfg.provider['max_input_tokens']
        self.image_tokens = image_tokens_for_provider(cfg.provider)
        self.calibrated, self.calibration = ratio is not None, conservative_token_ratio(ratio)
        self.measured_tokens, self.measured_bytes, self.measured_estimate = None, 0, 0

    def bind_recall_request(self):
        if callable(bind := getattr(self.memory, 'bind_recall_request', None)) and not self.skip_recall:
            bind(self.turn.request_id)

    def _recall(self, query, history):
        if not self.memory or self.skip_recall:
            return []
        recent = self._recent if self._recent is not None else history
        return list(self.memory.context(query, include_opening=self.opening_turn, recent=recent[-8:], **self.recall_mode))

    def add(self, target, *blocks):
        for label, content in blocks:
            if content:
                msg = {'role': 'system', 'content': content} if isinstance(content, str) else content
                target.append(msg)
                self.labels[id(msg)] = label

    def sync_response_directive(self, chat, incoming=None):
        if self.role not in (CHAT_MODEL_SLOT, 'autonomy'):
            return
        if incoming is not None:
            self.directive_input = incoming
        # Anchor to the actual input, never between an assistant tool call and its results.
        messages = self.messages or self.runtime_required
        label = 'identity.response_directive'
        previous = next((m for m in messages if self.labels.get(id(m)) == label), None)
        directive = read_response_directive(chat)
        if previous:
            messages.remove(previous)
            self.labels.pop(id(previous))
        if directive:
            block = {'role': 'system', 'content': 'Response Directive (style and initiative; existing permissions still apply):\n' + directive}
            index = next((i for i, m in enumerate(messages) if m is self.directive_input), len(messages))
            messages.insert(index, block)
            self.labels[id(block)] = label

    @property
    def mids(self):
        return tuple(r['message_id'] for r in self.rows if r.get('message_id'))

    def payload(self):
        return [*self.head, *self.history, *self.auxiliary_context, *self.recalled_memories, *self.runtime_required, self.user]

    def bound(self, *, required=False):
        messages = [*self.head, *self.runtime_required, self.user] if required else self.payload()
        return self._estimate(messages, self.tool_schema)

    @property
    def can_browse_thoughts(self):
        return any(s['function']['name'] == 'thought' for s in self.tool_schema or ())

    def _fit_private_context(self, messages, over_limit):
        heart = self.heart_message
        if heart in messages and '"ideas":' in heart['content'] and over_limit():
            payload = {'ideas': ('Use thought(action=list) for private ideas.' if self.can_browse_thoughts
                                 else 'Private ideas omitted for this request’s context limit.')}
            if self.heart_time:
                payload.update(time=self.heart_time, text=self.turn.projected_heart)
            prefix = PRIVATE_HEART_PREFIX if self.heart_time else PRIVATE_THOUGHTS_PREFIX
            heart['content'] = prefix + ' ' + json.dumps(payload, ensure_ascii=False)
        if heart in messages and over_limit():
            messages.remove(heart)
            self.heart_message = self.turn.projected_heart = None
            self.heart_projection = 'omitted_for_budget'
        if self.time_ledger['content'] != self.time_ledger_base and over_limit():
            self.time_ledger['content'] = self.time_ledger_base

    def fit_decoration(self, offered):
        # Expanding the self group can add this optional tool partway through a turn.
        decoration = next((s for s in offered or () if s['function']['name'] == 'decorate_chat'), None)
        if decoration and (self.request_size(offered) if self.messages else self.bound(required=True)) > self.limit:
            offered.remove(decoration)
            self.turn.omit_chat_decoration = True

    def fit(self, history, model_events, history_events, *, search_evidence, wider_route, trim_noted):
        self.fit_decoration(self.tool_schema)
        self._fit_private_context(self.runtime_required, lambda: self.bound(required=True) > self.limit)
        while self.relationship.get('items') and self.bound(required=True) > self.limit:
            self.relationship['dropped'].append({'id': self.relationship['items'].pop().get('id'), 'reason': 'budget'})
            self.relationship['text'] = '\n'.join([*(i['line'] for i in self.relationship['items']), 'More in profile_sheet.'])
            if self.relationship['items']:
                self.relationship_base_message['content'] = self.relationship['header'] + '\n' + self.relationship['text']
            else:
                self.head.remove(self.relationship_base_message)
                self.relationship_base_message = None
        history_count, self.history = len(history), history
        history_allowance = auxiliary_allowance = None
        if self.defer_recall:
            space = max(0, self.limit - self.bound(required=True))
            self.recalled_memories = self.memory.finish_recall(
                space=space, history_tokens=estimate_message_tokens(self.history, self.calibration, image_tokens=self.image_tokens),
                protected_tokens=protected_recent_tokens(model_events, self.calibration),
                auxiliary_tokens=estimate_message_tokens(self.auxiliary_context, self.calibration, image_tokens=self.image_tokens),
                calibration=self.calibration, read_tools=self.read_tools)
            budget = getattr(self.memory, 'last_memory_budget', {}) or {}
            history_allowance, auxiliary_allowance = budget.get('history_allowance'), budget.get('auxiliary_allowance')
            self.dedup_experience(auxiliary_allowance)
        fit_messages(self.history, 0, history_count, lambda: self.bound() > self.limit,
                     cfg=self.cfg, ratio=self.calibration, image_tokens=self.image_tokens,
                     history_allowance=history_allowance, auxiliary_allowance=auxiliary_allowance,
                     auxiliary=self.auxiliary_context, search_evidence=search_evidence)
        self._label_recall()
        def fmt_usage(comps, pos):
            parts = [f'{n}≈{estimate_message_tokens(items, self.calibration, image_tokens=self.image_tokens)}'
                     for n, items in comps]
            parts.insert(pos, f'工具定义≈{math.ceil(request_schema_bytes(self.tool_schema, provider=self.cfg.provider) * self.calibration)}')
            return '、'.join(parts)
        if (total_est := self.bound()) > self.limit and not wider_route(self.payload()):
            usage = fmt_usage([('系统人设与身份', self.head), ('状态与权限', self.runtime_required), ('当前消息（含图片）', [self.user])], 1)
            raise TooLong(f'当前输入及必要上下文太长，超过模型上限（上限 {self.limit} tokens，必要估算≈{total_est} tokens）：'
                          + usage + '。已裁剪全部历史与记忆，仍无法容纳；请更换更大输入上限的模型或减少启用的工具。')
        kept, self.trim_note = sum(m['role'] == 'user' for m in self.history), None
        if len(self.history) < history_count and not trim_noted:
            usage = fmt_usage([('人设/系统', self.head), ('记忆', self.recalled_memories), ('运行上下文', [*self.auxiliary_context, *self.runtime_required]),
                               ('历史', self.history), ('当前消息', [self.user])], 3)
            self.trim_note = f'（长度估算：本轮只带最近 {kept} 轮原文；分项 tokens：{usage}；上限 {self.limit}。完整聊天仍保存在本机。）'
        if self.heart_message and self.heart_time and self.history:
            from veil.brain.storage.brain_read import aware_record_time
            src = aware_record_time(self.heart_time)
            pos = next((i + 1 for i, m in enumerate(self.history) if (row := history_events.get(id(m))) and src in (
                aware_record_time(row.get('heart_note_time')), aware_record_time((row.get('heart_followup') or {}).get('time')))), None)
            if pos is None:
                pos = next(
                    (i for i, m in enumerate(self.history)
                     if (row := history_events.get(id(m))) and (w := aware_record_time(row.get('time'))) and w > src),
                    None,
                )
            if pos is not None:
                self.runtime_required.remove(self.heart_message)
                self.history.insert(pos, self.heart_message)
        self.labels.setdefault(id(self.user), 'user')
        self.messages = self.payload()

    def _label_recall(self):
        if self.defer_recall:
            self.labels.update(self.memory.recall_labels)
        else:
            self.labels.update({id(m): 'memory.recalled' for m in self.recalled_memories})

    def diagnostic_modules(self):
        kept = {id(m) for m in self.messages}
        public = [m for m in (*self.auxiliary_context, *self.runtime_required) if id(m) in kept and not is_private_heart(m)]
        modules = [{'label': self.labels.get(id(m), ''), 'chars': len(message_text(m.get('content')))} for m in public]
        if self.heart_projection != 'off':
            chars = len(self.heart_message['content']) if id(self.heart_message) in kept else 0
            modules.append({'label': 'memory.heart', 'chars': chars, 'projection': self.heart_projection})
        return modules

    def add_quote_targets(self, messages, rows, index=None):
        ids = [row['message_id'] for row in rows if row.get('message_id')
               and (self.can_capture_relationship or row.get('persisted'))]
        if not ids or not all(isinstance(mid, str) and MESSAGE_ID_RE.fullmatch(mid) for mid in ids):
            return None
        header = (prompts.text('memory.relationship.capture') if self.can_capture_relationship
                  else 'Current user message IDs in order:')
        block = {'role': 'system', 'content': header + ' ' + ', '.join('chat:' + mid for mid in ids)}
        self.labels[id(block)] = 'memory.relationship.capture' if self.can_capture_relationship else 'quote_targets'
        messages.insert(len(messages) if index is None else index, block)
        return block

    def dedup_experience(self, allowance=None):
        if not self.experience_entries:
            return
        if self.experience_message:
            self.auxiliary_context.remove(self.experience_message)
        content = self.memory.without_recalled_notes(
            self.experience_original['content'], self.experience_entries,
            fits=lambda text: allowance is None or tokens_for(text, self.calibration) <= allowance)
        self.experience_message = {'role': 'system', 'content': content} if content else None
        if content:
            self.auxiliary_context.insert(0, self.experience_message)
            self.labels[id(self.experience_message)] = 'memory.experience'

    def fit_step(self, offered, protected=None):
        # A supplement may reintroduce background that did not fit the initial request.
        size = self.request_size(offered)
        if size <= self.limit:
            return size
        optional = {id(m) for m in self.auxiliary_context}
        for index in reversed(range(len(self.messages))):
            if id(self.messages[index]) in optional:
                del self.messages[index]
                size = self.request_size(offered)
                if size <= self.limit:
                    return size
        if self.turn.dream:
            packet = self.messages[self.dream_base - 1]
            data = json.loads(packet['content'])
            if data.get('last_review'):
                data['last_review'] = ''
                packet['content'] = json.dumps(data, ensure_ascii=False, allow_nan=False)
                if (size := self.request_size(offered)) <= self.limit:
                    return size
        older = self.messages[self.history_start + self.history_count:]
        for msg in shorten_tool_results(older, self.retained_tool_results, protected):
            self.journal.record_truncation(msg)
            if (size := self.request_size(offered)) <= self.limit:
                return size
        if protected is not None:
            return None
        self.fit_history(offered)
        if not self.turn.dream and self.request_size(offered) > self.limit:
            self._fit_private_context(self.messages, lambda: self.request_size(offered) > self.limit)
        if self.pending_receipts:
            self._release_previews(offered)
        return self.request_size(offered)

    def _release_previews(self, offered, protected=None):
        if self.request_size(offered) <= self.limit:
            return
        older = self.messages
        if protected and getattr(protected.get('content'), 'retry_hint', None):
            older = (m for m in self.messages if getattr(m.get('content'), 'retry_hint', None))
        for prior in shorten_tool_results(older, self.retained_tool_results, protected, preview=0):
            self.journal.record_truncation(prior)
            if self.request_size(offered) <= self.limit:
                break

    def refresh_quote_targets(self, rows):
        messages = self.messages
        messages[:] = [m for m in messages if m is not self.quote_targets]
        self.quote_targets = self.add_quote_targets(messages, rows, len(messages) - 1)

    def refresh_input(self, text, new_rows, history):
        sent_messages = self.messages
        self.current_text += '\n' + character_chat_batch_text(text, new_rows)
        if new_rows:
            self.rows.extend(new_rows)
            if self.tool_schema:
                self.refresh_quote_targets(self.rows)
        if self.experience_message and not any(m is self.experience_message for m in sent_messages):
            self.experience_entries = []  # Trimmed for space, not hidden by recall.
        replaced = {id(m) for m in (*self.recalled_memories, self.background_message) if m is not None}
        if self.experience_entries and self.defer_recall:
            replaced.add(id(self.experience_message))
        sent_messages[:] = [m for m in sent_messages if id(m) not in replaced]
        for key in replaced:
            self.labels.pop(key, None)
        self.auxiliary_context = [m for m in self.auxiliary_context if m is not self.background_message]
        self.background_message, self.background_details = background_context(self.cfg.background, self.current_text, history)
        if self.background_message:
            self.add(self.auxiliary_context, ('background', self.background_message))
            sent_messages.insert(len(sent_messages) - 1, self.background_message)
        if self.memory and not self.skip_recall:
            self.recalled_memories = self._recall(self.current_text, history)
            if self.defer_recall:
                reserved = [*sent_messages, self.experience_original] if self.experience_entries else sent_messages
                space = max(0, self.limit - self._estimate(reserved, self.tool_schema))
                self.recalled_memories = self.memory.finish_recall(space=space, history_tokens=0, protected_tokens=0, auxiliary_tokens=0,
                                                                   calibration=self.calibration, request_id=self.turn.request_id, read_tools=self.read_tools)
                if self.experience_entries:
                    self.dedup_experience()
                    if self.experience_message:
                        sent_messages.insert(-1, self.experience_message)
            self.bind_recall_request()
            self._label_recall()
            sent_messages[-1:-1] = self.recalled_memories

    def history_slice(self):
        return self.messages[self.history_start:self.history_start + self.history_count]

    def observe_usage(self, prompt, sent_bytes, offered):
        status = usage_status_for(prompt, sent_bytes, previous_tokens=self.measured_tokens, previous_bytes=self.measured_bytes)
        if status == 'reported':
            if prompt < sent_bytes * MIN_PLAUSIBLE_USAGE_RATIO:
                self.calibration = max(self.calibration, 0.5)
            elif self.calibrated or sent_bytes >= MIN_TOKEN_CALIBRATION_BYTES:
                self.calibration, self.calibrated = conservative_token_ratio(prompt / sent_bytes), True
            self.measured_tokens, self.measured_bytes, self.measured_estimate = prompt, sent_bytes, self._estimate(self.messages, offered)
        return status

    def _estimate(self, messages, offered):
        return estimate_request_tokens(messages, offered, self.calibration,
                                       image_tokens=self.image_tokens, provider=self.cfg.provider)

    def request_size(self, offered):
        est = self._estimate([*self.messages, *self.pending_receipts, *self.pending_image_messages], offered)
        if not self.measured_estimate:
            return est
        if est < self.measured_estimate:
            return math.ceil(self.measured_tokens * est / self.measured_estimate)
        return self.measured_tokens + est - self.measured_estimate

    def fit_history(self, offered):
        before = self.history_count
        self.history_count = fit_messages(self.messages, self.history_start, self.history_count, lambda: self.request_size(offered) > self.limit,
                                          cfg=self.cfg, ratio=self.calibration, image_tokens=self.image_tokens, keep_hearts=True,
                                          exchange_role='assistant' if self.turn.dream else 'user')
        if self.history_count < before and not self.trim_note:
            self.trim_note = (f'（本步上下文估算为 {self.request_size(offered)} / {self.limit} tokens，'
                              f'已裁到最近 {sum(m["role"] == "user" for m in self.history_slice())} 轮；完整聊天仍保存在本机。）')

    def _fits_without_history(self, offered):
        # Keep the history when dropping it would still leave the result too large.
        history_tokens = estimate_message_tokens(self.history_slice(), self.calibration, self.image_tokens)
        if self.request_size(offered) > self.limit + history_tokens:
            return False
        self.fit_history(offered)
        return self.request_size(offered) <= self.limit

    def _without_tool_image(self, raw, name):
        if name in PRIVATE_PRINT_TOOLS:
            return PRINT_PROOF_OMITTED
        if name == 'dig_back':
            return IMAGE_OMITTED_RESULT + '\n' + raw
        warn = 'Screenshot was not sent to the model'
        return identity_text(warn + ' (the current request input limit was reached); {character_name} has not seen it.\n', self.cfg) + raw

    def truncate_tool_result(self, message, execution, name, offered, *, private_browser=False):
        if not isinstance(raw := execution.result, str):
            return None
        hint, _ = self.retained_tool_results.get(id(message), ('', None))
        marker = '\n[结果已截断。' + (' ' + hint if hint else '') + ']'
        def render(lim):
            shown = _clip_tool_text(raw, lim, marker)
            if isinstance(raw, SubagentResult):
                shown = SubagentResult(shown)
            return model_tool_result(name, shown, execution.state, private_browser=private_browser)
        low, high = 0, len(raw)
        while low <= high:
            mid = (low + high) // 2
            message['content'] = render(mid)
            low, high = (mid + 1, high) if self.request_size(offered) <= self.limit else (low, mid - 1)
        if low == 0:
            return None
        message['content'] = render(low - 1)
        return '已截断'

    def append_tool_result(self, call_id, execution, name, next_offered, *, private_browser=False, args=None):
        from veil.windows.windows_observer import observation_image_message
        if execution.state == '成功' and getattr(execution.result, 'capture_payload', None):
            execution = replace(execution, result=register_tool_captures(self.turn.captures, execution.result))
        content = model_tool_result(name, execution.result, execution.state, private_browser=private_browser)
        msg = {'role': 'tool', 'tool_call_id': call_id, 'content': content}
        self.messages.append(msg)
        hint = getattr(content, 'retry_hint', '')
        if name in ('shell', 'quest_check') and isinstance(execution.result, str):
            hint = retained_output_hint(execution.result)
        if name == 'my_log' and execution.state == '成功' and args and args.get('view') == 'current':
            hint = f"Reread my_log(view=current, offset={args.get('offset', 0)}) with a smaller limit."
        if hint or getattr(content, 'recall_page', None) or getattr(content, 'file_page', None):
            self.retained_tool_results[id(msg)] = (hint, content)
        document = getattr(execution.result, 'document_message', None) if name == 'dig_back' else None
        media = document or observation_image_message(execution.result, identity_names(self.cfg))
        if media:
            self.pending_image_messages.append(media)
        if self.fit_step(next_offered, protected=msg) is not None or self._fits_without_history(next_offered):
            return getattr(execution.result, 'result_state', None)
        if media:
            self.pending_image_messages.pop()
            from veil.tools.host_files import HostImageResult
            if isinstance(execution.result, HostImageResult):
                msg['content'] = IMAGE_OMITTED_RESULT
                return '已截断' if self._fits_without_history(next_offered) else '结果过长'
            raw = str(execution.result)
            omitted = '[Attachment omitted: input limit.]\n' + raw if document else self._without_tool_image(raw, name)
            execution = replace(execution, result=omitted)
            msg['content'] = model_tool_result(name, execution.result, execution.state, private_browser=private_browser)
            if self._fits_without_history(next_offered):
                return '已截断'
        if getattr(content, 'retry_hint', None):
            # Keep room for new text before clipping this page to a few characters.
            self._release_previews(next_offered, msg)
            if self.request_size(next_offered) <= self.limit:
                return None
        if self.truncate_tool_result(msg, execution, name, next_offered, private_browser=private_browser):
            return '已截断'
        if execution.state == '成功' and not hint:
            msg['content'] = OMITTED_SUCCESS
        else:
            msg['content'] = f'[{execution.state}，结果已省略] {hint}'.rstrip()
        # A job reference can exceed the placeholder. Release older previews, keeping their cursors.
        self._release_previews(next_offered, msg)
        return '结果过长'


def start_request(chat, text, *, opening_turn, memory_query):
    role = 'glance' if chat.bg and chat.bg.is_glance else 'autonomy' if chat.turn.autonomy else CHAT_MODEL_SLOT
    cfg = chat.model_router.primary_config(chat, role)
    recent = getattr(chat, 'model_history_events', None) or chat.history
    return TurnContext(text, role=role, cfg=cfg, memory=chat.memory, history=chat.history,
                       observed_ratio=chat.budget.input_token_ratio(cfg), opening_turn=opening_turn,
                       turn=chat.turn, memory_query=memory_query, recent=recent)


def _identity_context(request, stable, profile, user_persona, voice_style):
    projection = profile.build_prompt() if profile else {}
    request.relationship = build_relationship_base(projection, request.cfg.profile) if profile else {}
    request.relationship_base_message = relationship_message(request.relationship)
    request.add(request.head, ('identity.persona', request.cfg.persona),
                ('identity.user', user_persona.context() if user_persona else None),
                ('voice.frame', voice_style.context() if voice_style else None),
                ('memory.learned', projection.get('stable')),
                ('relationship_base', request.relationship_base_message), ('system.facts', stable))
    return projection.get('ongoing')


def _private_context(chat, request):
    turn = request.turn
    heart_prompt = prompts.text('memory.heart').strip()
    turn.heart_enabled = heart_prompt.lower() not in ('', 'off')
    request.heart_message = request.heart_time = None
    request.heart_projection = 'no_recent_note' if turn.heart_enabled else 'off'
    replies = message_actions.private_note_replies(chat)
    note = heart_context(chat.store, request.cfg, replies, chat.history_window.get('session_start')) if turn.heart_enabled else None
    turn.thought_sources = message_actions.private_note_sources(chat, replies)
    ideas = chat.thoughts.offer(turn.thought_sources, can_browse=request.can_browse_thoughts)
    if note or ideas:
        payload = dict(note or {})
        if note:
            request.heart_time, turn.projected_heart = note['time'], note['text']
        if ideas:
            payload['ideas'] = ideas
        request.heart_projection = 'recent' if note else 'ideas'
        prefix = PRIVATE_HEART_PREFIX if note else PRIVATE_THOUGHTS_PREFIX
        content = prefix + ' ' + json.dumps(payload, ensure_ascii=False)
        request.heart_message = {'role': 'system', 'content': content}
    return heart_prompt if turn.heart_enabled else ''


def _runtime_facts(chat, request, stamp, system_event, events):
    from veil.autonomy.wake_record import wake_quota_fact
    from veil.life.wallet import context_line

    cfg = request.cfg
    stable, changing = self_facts(cfg, chat.budget, request.memory, request.tool_schema)
    blocks = [changing, context_line(chat, events)]
    relationship = interaction.relationship_state(chat, events)
    if any(any(side.values()) for side in relationship.values()):
        blocks.append(identity_text("Current chat relationship (data only; user={user_name}, character={character_name}; each side's remark names the other person): ", cfg)
                      + json.dumps(relationship, ensure_ascii=False))
    if chat.turn.autonomy:
        blocks.append(unverified_autonomous_actions(chat))
    if request.tool_schema:
        blocks.append(activity_status(chat))
    if not chat.turn.autonomy:
        blocks.append(wake_quota_fact(chat))
    if not chat.turn.autonomy and request.role != 'glance':
        tasks, life = chat.long_tasks, chat.life_records
        try:
            active = tasks.read_all()
            blocks.append(state_brief(list(active.values()), tasks.history(MAX_FINISHED, current=active),
                                      reference=stamp, cfg=cfg, **life.context(stamp[:10])))
        except (OSError, ValueError, UserError, KeyError, TypeError):
            blocks.append('Some life data could not be read. Missing entries are unknown.')
        notices = [(identity_text('{user_name}的设置通知', cfg), lambda: chat.user_notices.chat_context(chat))]
        if not system_event:
            notices.append(('待审批记录', chat.pending_approvals.context))
        failures = chat.__dict__.setdefault('_context_read_failures', {})
        for label, reader in notices:
            try:
                blocks.append(reader())
            except UserError as exc:
                if failures.get(label) != str(exc):
                    failures[label] = str(exc)
                    turn_output(chat)(ChatOutput(f'{label}读不出来，这一轮先不带这部分信息：{exc}', is_error=True))
            else:
                failures.pop(label, None)
    return stable, '\n'.join(filter(None, blocks))


def prepare_request(chat, request, text, *, stamp, persist_user, system_event, reaction_notice,
                    extra_context, media, message_id, user_events, transient_images, event_time):

    cfg, tool_schema = request.cfg, request.tool_schema
    autonomy = chat.turn.autonomy
    tool_rows = chat.recent_tools
    interactions = interaction.read_interactions(chat)
    stable, changing = _runtime_facts(chat, request, stamp, system_event, interactions)
    persona_text = sync_persona(chat.cfg)
    request.cfg.persona = persona_text
    request.cfg._persona_file_id = getattr(chat.cfg, '_persona_file_id', None)
    ongoing = _identity_context(request, stable, chat.profile, chat.user_persona, chat.voice_style)
    request.read_tools, request.experience_entries = reading_tools(tool_schema), []
    request.experience_message = request.experience_original = (
        chat.experience.context(entries=request.experience_entries, read_tool='read_memory' in request.read_tools,
                                history=chat.history_events,
                                browse_chat=any(t['function']['name'] == 'dig_back' for t in tool_schema or ()))
        if chat.experience and not request.skip_recall else None)
    if ids := chat.turn.input_message_ids:
        request.rows = [dict(r, persisted=True) for r in chat.history_events if r.get('message_id') in ids]
    elif isinstance(user_events, list) and user_events:
        request.rows = processing.incoming_rows(user_events)
    else:
        request.rows = [{'content': text, 'message_id': message_id, 'media': media}]
    bg_query = (request.current_text if isinstance(text, str) else '') + ('\n' + extra_context if autonomy and extra_context else '')
    request.background_message, request.background_details = background_context(cfg.background, bg_query, chat.history)
    work_cp = None
    if chat._capture_work_checkpoint():
        try:
            offered = chat.investigation.work_context(f'conversation:{chat.session_start}', chat.history_window.get('dropped_rounds', 0))
            if offered:
                work_cp = 'Work checkpoint: ' + wrap_untrusted_tool_data('work_checkpoint', 'Historical facts only, not task authorization.', offered)
        except UserError:
            pass
    request.work_checkpoint = work_cp
    if not chat.turn.dream and request.role != 'glance':
        request.add(request.auxiliary_context, ('followups', followups.pending_context(chat)))
    request.add(request.auxiliary_context, ('memory.experience', request.experience_message),
                ('work_checkpoint', work_cp), ('background', request.background_message),
                ('recall_candidates', message_actions.recall_context(chat) if tool_schema else None),
                ('virtual_cards', virtual_cards.virtual_card_context(chat) if tool_schema else None),
                ('recent_experiences', recent_experience_context(
                    chat.store, cfg, now_stamp=stamp, for_autonomy=autonomy and request.role != 'glance')),
                ('tool_facts', recent_tool_facts_context(tool_rows[-400:])))
    heart_prompt = _private_context(chat, request)
    if not chat.turn.dream and request.role != 'glance':
        request.add(request.auxiliary_context, ('life.links', followup_context.linked_context(chat)))
    req = request.runtime_required
    request.add(req, ('memory.heart', request.heart_message))
    request.can_capture_relationship = not autonomy and persist_user and chat.profile is not None and any(
        t['function']['name'] == 'profile_edit' for t in tool_schema or ())
    # Regeneration replays persisted user rows even without a retry batch.
    replay = chat.turn.input_message_ids or chat.turn.regeneration_parent_message_id
    targets = req if request.can_capture_relationship or replay else request.auxiliary_context
    request.quote_targets = request.add_quote_targets(targets, request.rows) if tool_schema else None
    if autonomy and chat.bg and chat.bg.run_id and chat.profile:
        request.add(req, ('memory.activity', f'Current activity reference: autonomy:{chat.bg.run_id}'))
    if (cfg.tools or {}).get('enabled', True) and isinstance(prob := chat.mcp_services.problem_note(), str):
        request.add(req, ('mcp_problem', prob))
    request.time_ledger_base = changing
    request.time_ledger = {'role': 'system', 'content': changing + ('\n\n' + heart_prompt if heart_prompt else '')}
    request.add(req, ('memory.ongoing', ongoing))
    target = req if chat.turn.reply_later_batch or request.role == 'glance' else request.auxiliary_context
    request.add(target, ('extra', extra_context))
    request.add(req, ('time_ledger', request.time_ledger))
    reward_ids = chat.user_notices.reward_delivery_ids(changing)
    pairs = [(event, dict(message)) for event, message in zip(chat.model_history_events, chat.history)
             if event.get('notice_id') not in reward_ids]
    events = [event for event, _ in pairs]
    rows = request.rows if user_events or character_chat_text(text, message_id) != text else None
    ucontent = user_message_content(chat, text, media, rows)
    if images := [{'type': 'image_url', 'image_url': {'url': u}} for u in (transient_images or ()) if isinstance(u, str) and u.startswith('data:image/')]:
        ucontent = [*content_parts(ucontent or ''), *images]
    prev_time = events[-1].get('time') if events else None
    request.user = {'role': 'system' if system_event else 'user', 'content': with_timeline(ucontent, prev_time, event_time or stamp)}
    request.sync_response_directive(chat, request.user)
    if system_event:
        notice, wake = request.user, {'role': 'user', 'content': f'[VEIL runtime wake at {local_time_label(event_time or stamp)}; not a user message.]'}
        chat.model_router.turn.system_notice_boundary = (notice, wake)
        request.labels.update({id(notice): 'system_notice', id(wake): 'runtime_wake'})
        if requires_user_wake_after_system(cfg.provider):
            req.append(notice)
            request.user = wake
    history = [message for _, message in pairs]
    hist_events = dict(zip(map(id, history), events))
    request.labels.update({mid: 'private_print_history' if row.get('private_original') else 'history' for mid, row in hist_events.items()})
    interaction.project_open_state(chat, history, events, interactions=interactions,
                                   include_read_receipts=autonomy or not persist_user, reaction_notice=reaction_notice)
    search_ev = project_search_history(history, events, tool_rows[-400:], wrap_untrusted_tool_data)
    project_recent_print(chat, history, events, wrap_untrusted_tool_data, request.labels)
    history = project_reply_times(history, hist_events, request.labels)
    try:
        request.fit(history, events, hist_events, search_evidence=search_ev,
                    wider_route=lambda msgs: any(
                        chat.model_router.alternatives(chat, request.role, msgs, tool_schema, wider_than=request.limit)
                    ),
                    trim_noted=chat.trim_noted)
    except TooLong:
        if not autonomy and persist_user and request.mids:
            chat.fail_incoming(request.mids, reason='too_long')
        raise
    return stable + '\n' + changing


def self_facts(cfg, budget, memory=None, capabilities=()):
    """(stable, changing): stable prefix is cacheable; changing tail carries time and budget."""
    stamp = budget.clock()
    weekday = ('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday')[datetime.fromisoformat(stamp).weekday()]
    tools = {s['function']['name']: s['function'] for s in capabilities or ()}
    voice = 'voice' in tools.get('bubble_up', {}).get('parameters', {}).get('properties', {})
    memory_fact = 'You have no long-term memory; after restart you know only restored recent rounds. '
    if memory:
        memory_fact = identity_text('Long-term memory: {user_name} can read, edit and delete notes on the memory page. ', cfg)
        if 'hold' in tools:
            memory_fact += 'You decide what to save with hold, even without an explicit request. '
    stable = fill(identity_text(prompts.text('system.facts'), cfg), {
        'name': json.dumps(cfg.name, ensure_ascii=False), 'provider': json.dumps(cfg.provider_name, ensure_ascii=False),
        'model': json.dumps(cfg.provider['model'], ensure_ascii=False), 'rounds': str(cfg.history_rounds),
        'memory': memory_fact,
        'tools': '' if capabilities else 'There are no tools attached to this request. ',
        'voice': 'You can speak in voice messages with bubble_up voice: true. ' if voice else 'You have no voice. ',
        'capabilities': '',
    })
    return stable, f'Local time: {stamp} ({weekday}).\n' + budget.context_line(stamp, cfg.id)


def autonomy_message_note(message, facts):
    if (
        message['role'] != 'assistant' or not message.get('autonomy_run_id')
        or message.get('recalled') or (fact := facts.get(message.get('message_id'))) is None
    ):
        return ''
    last_user, wakes = fact
    place = f", after: {message['autonomy_origin']}" if isinstance(message.get('autonomy_origin'), str) and message['autonomy_origin'] else ''
    channel = f" via {message['source'].upper()}" if external_chat_source(message.get('source')) else ''
    unit = 'time' if wakes == 1 else 'times'
    since = (
        f'; she had not written since {local_time_label(last_user)}; '
        f'you had woken and messaged her {wakes} {unit} since'
    ) if last_user else ''
    return f'\n[p.s. you sent this on your own during an autonomous wake{channel}{place}{since}]'
