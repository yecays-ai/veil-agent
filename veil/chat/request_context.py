"""Measure model requests and fit tool-turn input without dispatching tools."""

import json
import math
import re
from bisect import bisect_left

from veil import prompts
from veil.brain.recent_experiences import heart_context, recent_experience_context
from veil.brain.recall.recall_budget import protected_recent_tokens, reading_tools
from veil.brain.relationship_base import build as build_relationship_base, message as relationship_message
from veil.chat import delivery as chat_delivery
from veil.chat.chat_search import project_search_history
from veil.tools.tool_activity import recent_tool_facts_context
from veil.chat.history_compaction import compacted_history_context
from veil.chat.interactions import (
    autonomy_message_note, is_interaction_states_note, private_note_replies, private_note_sources,
    project_open_interaction_states, project_open_read_receipts, recall_context)
from veil.chat.mcp_turn import PRIVATE_PRINT_TOOLS, PRINT_PROOF_OMITTED, project_recent_print
from veil.core.agent_types import identity_text, identity_names, SubagentResult, TooLong, UserError
from veil.core.facts import (
    estimate_message_tokens, estimate_request_tokens, image_tokens_for_provider, requires_user_wake_after_system,
    MIN_TOKEN_CALIBRATION_BYTES, MIN_PLAUSIBLE_USAGE_RATIO, conservative_token_ratio, usage_status_for,
    request_schema_bytes, wrap_untrusted_tool_data)
from veil.life.life_state import _time, local_time_label, time_separator
from veil.persona.background import background_context, context_chars

PRIVATE_HEART_PREFIX = 'Where I left off emotionally:'
OMITTED_RESULT = 'Tool result exceeded this request input limit and was omitted.'
IMAGE_OMITTED_RESULT = 'Image not sent; the model has not seen it.'
OMITTED_DISPLAY = 'The tool result exceeded this request limit and was omitted from the model context.'
QQ_CHANNEL_TAG = '[Lan sent this on QQ; she is away from the computer.]\n'
_UNTRUSTED_END = re.compile(
    r'</(untrusted_(?:mcp|browser|xiaohongshu|desktop_file|windows_desktop|host_output|web_history|tool_history|subagent)'
    r'(?:_[1-9][0-9]*)?)>\s*$')


def _clip_tool_text(text, end, notice):
    prefix = text[:end]
    closing = _UNTRUSTED_END.search(text)
    if closing and f'<{closing[1]}>' in prefix and end < closing.end():
        return f'{prefix[:closing.start()]}{notice}\n{closing.group().strip()}'
    return prefix + notice


def with_message_source(content, source):
    if source not in ('phone', 'desktop', 'qq'):
        return content
    prefix = f'[from {source}]'
    if isinstance(content, list):
        return [{**content[0], 'text': f"{prefix} {content[0]['text']}"}, *content[1:]]
    return f'{prefix} {content}' if content else prefix


def user_message_content(chat, text, media, user_events=None):
    """Keep lines, photos and voice in the order the user sent them."""
    events = [row for row in (user_events or []) if isinstance(row, dict)]
    if not events:
        return chat._photo_content(text, media)
    parts = []
    for row in events:
        content = row.get('content') if isinstance(row.get('content'), str) else ''
        row_media = row.get('media')
        if isinstance(row_media, dict):
            content = chat._photo_content(content or ('[图片]' if row_media.get('kind') != 'voice' else ''), row_media)
        if content:
            marked = with_message_source(content, row.get('source'))
            parts.extend(marked if isinstance(marked, list) else [{'type': 'text', 'text': marked}])
    if not parts:
        return text
    return parts[0]['text'] if len(parts) == 1 and parts[0]['type'] == 'text' else parts


def with_timeline(content, previous, current):
    """The same boundary and absolute minute lead for a current message and its next history row."""
    if _time(current) is None:
        return content
    label = local_time_label(current)
    stamp = '' if previous is not None and local_time_label(previous) == label else f'[{label}] '
    boundary = time_separator(previous, current)
    lead = (boundary + '\n' if boundary else '') + stamp
    if not lead:
        return content
    if isinstance(content, list):
        return [{'type': 'text', 'text': lead.rstrip()}, *content]
    return lead + str(content or '')


def autonomy_message_facts(rows, id_for=None):
    """First row of each wake: her last message before it and the wakes since, from the whole log."""
    facts, seen_runs, last_user, wakes_since = {}, set(), None, set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        when = row.get('time') if isinstance(row.get('time'), str) else ''
        if row.get('role') == 'user' and not row.get('recalled'):
            last_user, wakes_since = when or None, set()
        elif row.get('role') == 'assistant' and row.get('autonomy_run_id'):
            run = str(row['autonomy_run_id'])
            if run not in seen_runs:
                seen_runs.add(run)
                if when:
                    wakes_since.add(run)
                facts[id_for(row) if id_for is not None else row.get('message_id')] = (last_user, len(wakes_since))
    return facts


def model_history_messages(chat, events, photo_placeholder, autonomy_facts):
    """Format each visible row for the model; keep private print originals off the UI."""
    history, previous = [], None
    for message in events:
        role, content = message['role'], message['content']
        if message.get('recalled'):
            content = '[Message recalled]'
        else:
            if role == 'user' and isinstance(content, str):
                content = content.removeprefix(QQ_CHANNEL_TAG)  # retired channel tag
            if (message.get('origin') in ('approval_receipt', 'tool_receipt', 'private_interaction_notice')
                    or message.get('notice_kind') == 'interrupted_wake'):
                original = message.get('private_original')
                label = 'Private notification · Interaction:' if message.get('private_notice') else 'Chat timeline:'
                content = wrap_untrusted_tool_data('timeline_receipt', label,
                                                   content + ('\nPrinted text: ' + original if original else ''))
            if role == 'assistant':
                if isinstance(message.get('media'), dict) and message['media'].get('mime') == 'audio/mpeg':
                    content = '[voice message] ' + content
                names = [item['name'] for item in message.get('attachments') or []
                         if isinstance(item, dict) and isinstance(item.get('name'), str)]
                if names:
                    content = (content + '\n' if content else '') + f'[Sent files: {json.dumps(names, ensure_ascii=False)}]'
                if message.get('reply_to'):
                    content = '[Quoted a user message] ' + content
                source = message.get('capture_source')
                if isinstance(source, dict):
                    parts = ' | '.join(filter(None, (str(source.get(k) or '').strip() for k in ('summary', 'source'))))
                    if parts:
                        content = (content + '\n' if content.strip() else '') + '[Shared captured image: ' + parts + ']'
            elif role == 'user' and isinstance(message.get('media'), dict):
                try:
                    content = chat._photo_content(content, message['media'])
                except UserError:
                    content = photo_placeholder + ('\n' + content if content != '[图片]' else '')
            if note := autonomy_message_note(message, autonomy_facts):
                content += note
            if role == 'user':
                content = with_message_source(content, message.get('source'))
        content = with_timeline(content, previous, message.get('time'))
        previous = message.get('time')
        history.append({'role': role, 'content': content})
    return history


def is_private_heart(message):
    content = message.get('content')
    return (message.get('role') == 'system' and isinstance(content, str)
            and content.startswith(PRIVATE_HEART_PREFIX))


def first_exchange_end(messages, start, stop, role='user'):
    end = start + 1
    while end < stop and messages[end]['role'] != role:
        end += 1
    return end


def fit_messages(messages, history_start, history_count, over_limit, *, degrade_photo,
                 ratio, image_tokens, history_allowance=None, auxiliary_allowance=None,
                 search_evidence=None, auxiliary=None, recalled=None, keep_hearts=False):
    """Trim optional blocks and then whole oldest exchanges until `over_limit` is false."""
    def trim_history(exceeds):
        history = messages[history_start:history_start + history_count]
        for message in history:
            if search_evidence and id(message) in search_evidence:
                message['content'] = search_evidence.pop(id(message))
                return 0
        if degrade_photo and degrade_photo(history):
            return 0
        stop = history_start + history_count
        if auxiliary is not None:
            auxiliary[:] = [m for m in auxiliary if not is_interaction_states_note(m)]
        # Once evidence and photos are exhausted, find the shortest removable prefix.
        ends = [i for i in range(1, len(history)) if history[i]['role'] == 'user'] + [len(history)]
        if keep_hearts and any(map(is_private_heart, history)):
            end = ends[0]
            messages[history_start:stop] = history[end:] + [m for m in history[:end] if is_private_heart(m)]
            return end

        def fits(end):
            del messages[history_start:history_start + end]
            try:
                return not exceeds(end)
            finally:
                messages[history_start:history_start] = history[:end]

        # If no prefix suffices, exhaust history before trimming recall.
        cut = ends[bisect_left(ends, True, hi=len(ends) - 1, key=fits)]
        del messages[history_start:history_start + cut]
        return cut

    if history_allowance is not None:
        def above_share(removed):
            return estimate_message_tokens(messages[history_start:history_start + history_count - removed],
                                           ratio, image_tokens) > history_allowance
        while history_count and above_share(0):
            history_count -= trim_history(above_share)
    if auxiliary_allowance is not None:
        while auxiliary and estimate_message_tokens(auxiliary, ratio, image_tokens) > auxiliary_allowance:
            auxiliary.pop()
    while over_limit() and (auxiliary or history_count or recalled):
        if auxiliary:
            auxiliary.pop()
        elif history_count:
            history_count -= trim_history(lambda _: over_limit())
        else:
            recalled.pop()
    return history_count


def fit_initial_context(history, recalled, auxiliary, search_evidence,
                        history_allowance, auxiliary_allowance, ratio, image_tokens,
                        over_limit, degrade_photo):
    fit_messages(history, 0, len(history), over_limit, degrade_photo=degrade_photo,
                 history_allowance=history_allowance, auxiliary_allowance=auxiliary_allowance,
                 ratio=ratio, image_tokens=image_tokens, search_evidence=search_evidence,
                 auxiliary=auxiliary, recalled=recalled)


class ToolRequestContext:
    """Fit the payload of one tool turn. This module does not run tools or send requests."""

    def __init__(self, messages, history_start, history_count, provider, ratio, *,
                 degrade_photo, log_tool, trim_note='', cfg=None):
        self.cfg, self.loop_messages = cfg, list(messages)
        self.history_start, self.history_count = history_start, history_count
        self.interaction_note = next((m for m in messages[history_start + history_count:-1]
                                      if is_interaction_states_note(m)), None)
        self.degrade_photo, self.log_tool, self.trim_note = degrade_photo, log_tool, trim_note
        self.pending_image_messages, self.results = [], {}
        self.set_provider(provider, ratio)

    def set_provider(self, provider, ratio):
        self.provider, self.limit = provider, provider['max_input_tokens']
        self.image_tokens = image_tokens_for_provider(provider)
        self.calibrated = ratio is not None
        self.calibration = conservative_token_ratio(ratio)
        self.measured_tokens, self.measured_bytes, self.measured_estimate = None, 0, 0

    def history(self):
        return self.loop_messages[self.history_start:self.history_start + self.history_count]

    def observe_usage(self, prompt, sent_bytes, offered):
        status = usage_status_for(prompt, sent_bytes, previous_tokens=self.measured_tokens,
                                  previous_bytes=self.measured_bytes)
        if status == 'reported':
            if prompt < sent_bytes * MIN_PLAUSIBLE_USAGE_RATIO:
                self.calibration = max(self.calibration, 0.5)
            elif self.calibrated or sent_bytes >= MIN_TOKEN_CALIBRATION_BYTES:
                self.calibration, self.calibrated = conservative_token_ratio(prompt / sent_bytes), True
            self.measured_tokens, self.measured_bytes = prompt, sent_bytes
            self.measured_estimate = self._estimate(offered)
        return status

    def _estimate(self, offered):
        return estimate_request_tokens([*self.loop_messages, *self.pending_image_messages],
                                       offered, self.calibration, image_tokens=self.image_tokens)

    def request_size(self, offered):
        estimate = self._estimate(offered)
        if not self.measured_estimate:
            return estimate
        # New content gets one safety margin; removing schemas cannot erase the remaining prompt.
        if estimate < self.measured_estimate:
            return math.ceil(self.measured_tokens * estimate / self.measured_estimate)
        return self.measured_tokens + estimate - self.measured_estimate

    def fit_history(self, offered):
        if self.request_size(offered) > self.limit:
            self.loop_messages[:] = [m for m in self.loop_messages if m is not self.interaction_note]
        before = self.history_count
        self.history_count = fit_messages(
            self.loop_messages, self.history_start, self.history_count,
            lambda: self.request_size(offered) > self.limit, degrade_photo=self.degrade_photo,
            ratio=self.calibration, image_tokens=self.image_tokens, keep_hearts=True)
        if self.history_count < before and not self.trim_note:
            self.trim_note = (f'（工具调用后的上下文估算为 {self.request_size(offered)} / {self.limit} tokens，'
                              f'已裁到最近 {sum(m["role"] == "user" for m in self.history())} 轮；完整聊天仍保存在本机。）')

    def fit_old_tool_results(self, offered, protected=None):
        """Mask the oldest observations from this turn before trimming chat history."""
        if (size := self.request_size(offered)) <= self.limit:
            return size
        notice = '\n[这条较早的工具结果已缩短，需要可再取一次。]'
        for message in self.loop_messages[self.history_start + self.history_count:]:
            content = message.get('content')
            if protected is message or message.get('role') != 'tool' or not isinstance(content, str):
                continue
            if len((shortened := _clip_tool_text(content, 600, notice))) >= len(content):
                continue
            message['content'] = shortened
            if (call_id := message.get('tool_call_id')) in self.results:
                summary, log_id = self.results[call_id]
                summary['result_state'] = '已截断'
                self.log_tool(summary['tool'], summary['path'], summary['state'], call_id=log_id,
                              detail='本轮较早的工具结果已缩短，模型可按需重新获取。',
                              result_state='已截断', _observe_runtime=False)
            if (size := self.request_size(offered)) <= self.limit:
                return size
        return None

    def _without_tool_image(self, raw, name):
        if name in PRIVATE_PRINT_TOOLS:
            return PRINT_PROOF_OMITTED
        warning = ('The note pictures were not sent to the model' if name == 'xiaohongshu'
                   else 'Screenshot was not sent to the model')
        return identity_text(warning + ' (the current request input limit was reached); '
                             '{character_name} has not seen it.\n', self.cfg) + raw

    def truncate_tool_result(self, message, execution, name, offered, screenshot_omitted=False):
        """Keep the largest result prefix that fits in the current input budget."""
        raw = execution.result if isinstance(execution.result, str) else None
        if raw is None or (screenshot_omitted and name == 'read_image'):
            return None
        if screenshot_omitted:
            raw = self._without_tool_image(raw, name)
        marker = '\n[结果已截断，完整内容未提供。]'
        kind = SubagentResult if isinstance(execution.result, SubagentResult) else str

        def render(limit):
            return model_tool_result(name, kind(_clip_tool_text(raw, limit, marker)), execution.state)
        low, high = 0, len(raw)
        while low <= high:
            mid = (low + high) // 2
            message['content'] = render(mid)
            low, high = (mid + 1, high) if self.request_size(offered) <= self.limit else (low, mid - 1)
        if low == 0:
            return None
        message['content'] = render(low - 1)
        return _clip_tool_text(raw, low - 1, marker)

    def append_tool_result(self, call, execution, name, next_offered, *, reply_note=""):
        from veil.windows.windows_observer import observation_image_message
        display = model_tool_result(name, execution.result, execution.state)
        message = {'role': 'tool', 'tool_call_id': call.id,
                   'content': display + reply_note if isinstance(display, str) else display}
        state = execution.state
        self.loop_messages.append(message)
        image = observation_image_message(execution.result, identity_names(self.cfg))
        if image:
            self.pending_image_messages.append(image)
        pending = bool(image)
        omitted_content = IMAGE_OMITTED_RESULT if name == 'read_image' else OMITTED_RESULT
        omitted_display = '图片未发送，模型没有看到画面。' if name == 'read_image' else OMITTED_DISPLAY
        def omit_image():
            nonlocal pending
            self.pending_image_messages.pop()
            pending = False
            if name == 'read_image':
                message['content'] = omitted_content
                return omitted_display
            message['content'] = model_tool_result(
                name, self._without_tool_image(str(execution.result), name), state)
            return ('帖子文字已读取；图片因输入长度上限未发送。' if name == 'xiaohongshu'
                    else '界面文字已读取；截图因输入长度上限未发送。')
        # Prefer losing an oversized observation to evicting ordinary conversation.
        if self.fit_old_tool_results(next_offered, protected=message) is not None:
            return display, state
        history_tokens = estimate_message_tokens(self.history(), self.calibration, self.image_tokens)
        size = self.request_size(next_offered)
        if pending and size > self.limit + history_tokens:
            display, state = omit_image(), '已截断'
        if self.request_size(next_offered) <= self.limit + history_tokens:
            self.fit_history(next_offered)
        size = self.request_size(next_offered)
        if size > self.limit and pending:
            display, state = omit_image(), '结果过长'
            size = self.request_size(next_offered)
        if size <= self.limit:
            return display, state
        clipped = self.truncate_tool_result(message, execution, name, next_offered, screenshot_omitted=bool(image))
        if clipped is not None:
            return '工具结果已截断，以下为部分内容：\n' + clipped, '已截断'
        if state == '成功' and omitted_display == OMITTED_DISPLAY:
            omitted_content = 'The tool succeeded, but its result was omitted. ' + omitted_content
            omitted_display = '工具已执行成功；' + omitted_display
        message['content'] = omitted_content
        return omitted_display, '结果过长'


def empty_memory_notice(message):
    """True only for a generated empty recall/opening block, never a real memory story."""
    if not isinstance(message, dict) or message.get('role') != 'system':
        return False
    return message.get('content') in {prompts.text(f'memory.{kind}.head') + '\n' + prompts.text(f'memory.{kind}.empty')
                                      for kind in ('recall', 'opening')}


def message_field(message, name):
    """Read one message field, including provider extras kept outside the SDK's typed attributes."""
    if not isinstance(name, str) or not name:
        return None
    value = getattr(message, name, None)
    if value is None:
        extra = getattr(message, 'model_extra', None)
        value = extra.get(name) if isinstance(extra, dict) else None
    return value


def reasoning_field_for(provider):
    """The exact field this model uses for reasoning, never an implicit alias."""
    field = (provider or {}).get('reasoning_field')
    return field if field in ('reasoning_content', 'reasoning') else 'reasoning_content'


def copy_reasoning(record, message, field='reasoning_content'):
    """Copy reasoning under the provider's own field name and remove the alias field."""
    for other in ('reasoning_content', 'reasoning'):
        if other != field:
            record.pop(other, None)
    value = message_field(message, field)
    if isinstance(value, str) and value:
        record[field] = value
        return value
    return None


def assistant_retry_turn(message, content, reasoning_field='reasoning_content'):
    """His reply put back before the program asks him to try again, keeping its own reasoning field."""
    turn = {'role': 'assistant', 'content': content}
    copy_reasoning(turn, message, reasoning_field)
    return turn


def model_tool_result(name, result, state):
    """Preserve tool data and failures, wrapping untrusted external results."""
    if not isinstance(result, str):
        return result
    if name == 'subagent' or isinstance(result, SubagentResult):
        return wrap_untrusted_tool_data('subagent', prompts.text('safety.untrusted_subagent'), result)
    if name in ('run_command', 'long_task_status', 'run_lab_python'):
        return wrap_untrusted_tool_data('host_output', prompts.text('safety.untrusted_host_output'), result)
    if state != '成功':
        return result
    from veil.windows.windows_interaction import WINDOWS_DESKTOP_TOOL_NAMES
    for kind, key, match in (
            ('xiaohongshu', 'safety.untrusted_xiaohongshu', name.startswith('mcp__xiaohongshu__')),
            ('mcp', 'safety.untrusted_mcp', name.startswith('mcp__')),
            ('browser', 'safety.untrusted_browser', name == 'browser'),
            ('windows_desktop', 'safety.untrusted_windows', name in WINDOWS_DESKTOP_TOOL_NAMES)):
        if match:
            return wrap_untrusted_tool_data(kind, prompts.text(key), result)
    return result



def start_request(chat, text, *, opening_turn, autonomy, memory_query):
    role = 'glance' if chat.bg and chat.bg.is_glance else 'autonomy' if autonomy else 'peter'
    cfg = chat.model_router.primary_config(chat, role)
    return InitialRequest(text, role=role, cfg=cfg, memory=chat.memory, history=chat.history,
                          observed_ratio=chat.budget.input_token_ratio(cfg), opening_turn=opening_turn,
                          autonomy=autonomy, memory_query=memory_query)


def _private_note(chat, stamp, autonomy, enabled):
    if not enabled:
        return None, None, None, None
    replies = private_note_replies(chat)
    note = heart_context(chat.store, chat.cfg, replies, getattr(chat, 'history_window', {}).get('cutoff'),
                         now_stamp=stamp, autonomous=autonomy)
    sources = private_note_sources(chat, replies)
    channel = 'glance_shown_at' if (chat.bg and chat.bg.is_glance) else 'shown_at' if autonomy else 'chat_shown_at'
    ideas = chat.thoughts.offer(channel, sources)
    return note, sources, channel, ideas


def prepare_request(chat, request, text, *, dropped, stamp, autonomy, persist_user, system_event,
                    tool_schema, tool_rows, reaction_notice, stable, changing, extra_context, media,
                    message_id, reply_later_batch, user_events, transient_images, event_time, capability_snapshot):
    cfg = request.cfg
    request.add_identity(chat.profile, stable, chat.user_persona.context() if chat.user_persona else None,
                         chat.voice_style.context() if chat.voice_style else None)
    request.prepare_input(text, media, message_id, user_events, tool_schema, chat.tool_aliases,
                          getattr(chat, 'experience', None))
    background = (text if isinstance(text, str) else '') + ('\n' + extra_context if autonomy and extra_context else '')
    request.background_message, request.background_details = background_context(cfg.background, background, chat.history)
    work_checkpoint = None
    if not autonomy and not (chat.bg and chat.bg.is_glance) and (cfg.context or {}).get('work_checkpoint', True):
        try:
            chat.investigation.capture_work()
            offered = chat.investigation.work_context(
                chat._conversation_key(), (getattr(chat, 'history_window', {}) or {}).get('dropped_rounds', 0))
        except UserError:
            offered = ''
        if offered:
            work_checkpoint = 'Work checkpoint: ' + wrap_untrusted_tool_data(
                'work_checkpoint', 'Historical facts only, not task authorization.', offered)
    from veil.windows.screen_pop import screen_pop_history_context
    request.auxiliary_context = []
    request.add(request.auxiliary_context,
        ('work_checkpoint', work_checkpoint), ('background', request.background_message),
        ('recall_candidates', recall_context(chat) if tool_schema else None),
        ('virtual_cards', chat_delivery.virtual_card_context(chat) if tool_schema else None),
        ('recent_experiences', recent_experience_context(
            chat.store, cfg, now_stamp=stamp, for_autonomy=autonomy and request.role != 'glance')),
        ('tool_facts', recent_tool_facts_context(tool_rows[-400:])),
        ('extra', None if reply_later_batch else extra_context), ('screen_pop', screen_pop_history_context(tool_rows)))
    heart_prompt = prompts.text('memory.heart').strip()
    request.heart_enabled = heart_prompt.lower() not in ('', 'off')
    request._private_context(*_private_note(chat, stamp, autonomy, request.heart_enabled))
    request.add_history_notes(compacted_history_context(chat, groups=dropped))
    profile_edit = chat.active_tool_aliases.get('profile_edit', 'profile_edit') if (
        not autonomy and persist_user and chat.profile and chat.tool_mode) else None
    request.add_runtime(changing, heart_prompt, capability_snapshot, profile_edit,
                        chat.mcp_services.problem_note() if (cfg.tools or {}).get('enabled', True) else None,
                        extra_context if reply_later_batch else None)
    content = chat._user_content(text, media, request.rows if user_events else None)
    events = getattr(chat, 'model_history_events', chat.history_events)[:len(chat.history)]
    request.add_user(content, transient_images, events, event_time or stamp, system_event)
    if system_event:
        chat.model_router.turn.system_notice_boundary = request.system_notice_boundary
    history = [dict(message) for message in chat.history]
    if autonomy or not persist_user:
        project_open_read_receipts(chat, history, events)
    if interaction_note := project_open_interaction_states(chat, events, reaction_notice=reaction_notice):
        request.labels[id(interaction_note)] = 'interaction_states'
        request.auxiliary_context.append(interaction_note)
    project_recent_print(chat, history, events, wrap_untrusted_tool_data, request.labels)

    def wider_route(messages):
        return any(chat.model_router.alternatives(chat, request.role, messages, tool_schema, wider_than=request.limit))

    try:
        request.fit(history, events, tool_rows=tool_rows[-400:], degrade_photo=chat._degrade_oldest_history_photo,
                    wider_route=wider_route, trim_noted=chat.trim_noted)
    except TooLong:
        if not autonomy and persist_user and request.mids:
            chat.fail_incoming(request.mids, reason='too_long')
        raise
    chat.trim_note = request.trim_note
    if request.trim_note:
        chat.trim_noted = True


class InitialRequest:
    """The first request and the input-dependent blocks that can change mid-turn."""

    def bind_recall_request(self, request_id):
        self.recall_id = request_id = str(request_id or '')
        if callable(bind := getattr(self.memory, 'bind_recall_request', None)) and not self.skip_recall:
            bind(request_id)
        return request_id

    def __init__(self, text, *, role, cfg, memory, history, observed_ratio, opening_turn, autonomy, memory_query):
        self.memory, self.opening_turn = memory, opening_turn
        self.role, self.cfg = role, cfg
        is_glance = role == 'glance'
        self.current_text, self.skip_recall = str(text), is_glance
        wake = autonomy and isinstance(memory_query, str)
        self.recall_mode = {'wake': True} if wake else {'rotate': bool(autonomy)}
        self.defer_recall = bool(self.memory and not self.skip_recall and getattr(self.memory, 'budgets_recall', None) is True)
        self.recall_context_kwargs = {'defer': True} if self.defer_recall else {}
        self.recalled_memories = self._recall(memory_query if wake else text, history)
        self.observed_ratio = observed_ratio
        self.calibration = conservative_token_ratio(self.observed_ratio)
        self.image_tokens, self.limit = image_tokens_for_provider(cfg.provider), cfg.provider['max_input_tokens']

    def _recall(self, query, history):
        if not self.memory or self.skip_recall:
            return []
        return list(self.memory.context(
            query, include_opening=self.opening_turn, recent=history[-8:],
            **self.recall_context_kwargs, **self.recall_mode))

    def _sync_capture(self, messages, insert_at=None):
        refs, capture = self.mids, None
        if self.can_capture_relationship and refs and all(
                isinstance(ref, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,100}', ref) for ref in refs):
            capture = {'role': 'system', 'content': prompts.text('memory.relationship.capture')
                       + ' ' + ', '.join('chat:' + ref for ref in refs)}
        previous = getattr(self, 'relationship_capture', None)
        if previous in messages:
            index = messages.index(previous)
            messages[index:index + 1] = [capture] if capture else []
        elif capture is not None:
            messages.insert(len(messages) if insert_at is None else insert_at, capture)
        self.relationship_capture = capture
        if capture is not None:
            self.labels[id(capture)] = 'memory.relationship.capture'

    def add(self, target, *blocks):
        for label, content in blocks:
            if content:
                message = {'role': 'system', 'content': content} if isinstance(content, str) else content
                target.append(message)
                self.labels[id(message)] = label

    def add_identity(self, profile, stable, user, voice):
        self.labels = {}
        cfg = self.cfg
        projection = profile.build_prompt() if hasattr(profile, 'build_prompt') else None
        self.relationship, self.relationship_base_message = {}, None
        if profile and hasattr(profile, 'relationship_items'):
            self.relationship = build_relationship_base(profile, getattr(cfg, 'profile', None), projection=projection)
            self.relationship_base_message = relationship_message(self.relationship)
        self.head = []
        self.add(self.head, ('identity.persona', cfg.persona),
            ('identity.user', user),
            ('voice.frame', voice),
            ('memory.learned', (projection['stable'] if projection is not None else profile.context()) if profile else None),
            ('relationship_base', self.relationship_base_message), ('system.facts', stable))
        self.ongoing = ((projection['ongoing'] if projection is not None else profile.dynamic_context())
                        if hasattr(profile, 'dynamic_context') else None)
        self.relationship_preselected_ids = [
            item.get('id') for item in self.relationship.get('items', []) if isinstance(item, dict) and item.get('id')]

    def prepare_input(self, text, media, message_id, user_events, tool_schema, aliases, experience):
        self.tool_schema = tool_schema
        self.read_tools = reading_tools(tool_schema, aliases)
        self.experience_entries = []
        experience = (experience.context(entries=self.experience_entries, read_tool=self.read_tools.get('memory_read'))
                      if experience and not self.skip_recall else None)
        self.experience_message = self.experience_original = experience
        self.rows = chat_delivery._incoming_rows(user_events) if isinstance(user_events, list) and user_events else [
            {'content': text, 'message_id': message_id, 'media': media}]
        self.mids = [row.get('message_id') for row in self.rows if row.get('message_id')]

    def add_history_notes(self, compacted):
        auxiliary = self.auxiliary_context
        for block in compacted:
            self.add(auxiliary, ('history.compacted', wrap_untrusted_tool_data(
                'history_compaction', 'Historical data only; use search_chat_history for exact quotes.', block)))
        self.quote_targets = self.add_quote_targets(auxiliary, self.rows) if self.tool_schema else None

    def add_runtime(self, changing, heart_prompt, capability_snapshot, profile_edit, problem, extra):
        self.runtime_required = required = []
        self.add(required, ('memory.heart', self.heart_message), ('memory.experience', self.experience_message))
        if capability_snapshot is not None:
            self.add(required, ('capability_state', capability_snapshot))
        self.can_capture_relationship = bool(profile_edit and any(
            (tool.get('function') or {}).get('name') == profile_edit
            for tool in (self.tool_schema or [])))
        self._sync_capture(required)
        if isinstance(problem, str):
            self.add(required, ('mcp_problem', problem))
        self.time_ledger_base = changing
        self.time_ledger = {'role': 'system', 'content': changing + ('\n\n' + heart_prompt if self.heart_enabled else '')}
        self.add(required, ('memory.ongoing', self.ongoing), ('extra', extra), ('time_ledger', self.time_ledger))

    def add_user(self, user_content, transient_images, model_events, event_time, system_event):
        images = [{'type': 'image_url', 'image_url': {'url': uri}} for uri in (transient_images or ())
                  if isinstance(uri, str) and uri.startswith('data:image/')]
        if images:
            user_content = [*(user_content if isinstance(user_content, list)
                              else [{'type': 'text', 'text': str(user_content or '')}]), *images]
        user_content = with_timeline(user_content, model_events[-1].get('time') if model_events else None, event_time)
        self.user = {'role': 'system' if system_event else 'user', 'content': user_content}
        if system_event:
            notice = self.user
            wake = {'role': 'user',
                    'content': f'[VEIL runtime wake at {local_time_label(event_time)}; not a user message.]'}
            self.system_notice_boundary = (notice, wake)
            self.labels.update({id(notice): 'system_notice', id(wake): 'runtime_wake'})
            if requires_user_wake_after_system(self.cfg.provider):
                self.runtime_required.append(notice)
                self.user = wake

    def payload(self):
        return [*self.head, *self.history, *self.auxiliary_context, *self.recalled_memories,
                *self.runtime_required, self.user]

    def bound(self, *, required=False):
        messages = [*self.head, *self.runtime_required, self.user] if required else self.payload()
        return estimate_request_tokens(messages, self.tool_schema, self.calibration, image_tokens=self.image_tokens)

    def _fit_private_context(self, messages, over_limit):
        heart = self.heart_message
        if heart in messages and self.thought_offer and self.heart_time and over_limit():
            # Preserve the feeling before optional ideas under budget pressure.
            heart['content'] = PRIVATE_HEART_PREFIX + ' ' + json.dumps(
                {'time': self.heart_time, 'text': self.projected_heart}, ensure_ascii=False)
            self.thought_offer = None
        if heart in messages and over_limit():
            messages.remove(heart)
            self.heart_message = self.projected_heart = self.thought_offer = None
            self.heart_projection = 'omitted_for_budget'
        if self.time_ledger['content'] != self.time_ledger_base and over_limit():
            self.time_ledger['content'] = self.time_ledger_base

    def fit(self, history, model_events, *, tool_rows, degrade_photo, wider_route, trim_noted):
        self._fit_private_context(self.runtime_required, lambda: self.bound(required=True) > self.limit)
        # Drop whole relationship entries before touching the newest exchange.
        while self.relationship.get('items') and self.bound(required=True) > self.limit:
            self.relationship['dropped'].append({'id': self.relationship['items'].pop().get('id'), 'reason': 'budget'})
            self.relationship['text'] = '\n'.join(item['line'] for item in self.relationship['items'])
            self.relationship.update(degraded=True, reason='budget', chars=len(self.relationship['text']),
                                     dropped_total=self.relationship['dropped_total'] + 1)
            if self.relationship['items']:
                self.relationship_base_message['content'] = self.relationship['header'] + '\n' + self.relationship['text']
            else:
                self.head.remove(self.relationship_base_message)
                self.relationship_base_message = None
        history_count = len(history)
        self.history = history
        history_events = {id(m): (model_events[i] if i < len(model_events) else {}) for i, m in enumerate(self.history)}
        self.labels.update({mid: 'private_print_history' if row.get('private_original') else 'history'
                            for mid, row in history_events.items()})
        # Keep ordinary chat stable; read receipts still attach in wake and replay.
        search_evidence = project_search_history(
            self.history, model_events, tool_rows,
            wrap_untrusted_tool_data) if self.history else {}
        # Split the available input between history, memory and optional context.
        history_allowance = auxiliary_allowance = self.memory_space = None
        if self.defer_recall and self.memory:
            self.memory_space = space = max(0, self.limit - self.bound(required=True))
            self.recalled_memories = self.memory.finish_recall(
                space=space,
                history_tokens=estimate_message_tokens(self.history, self.calibration, image_tokens=self.image_tokens),
                protected_tokens=protected_recent_tokens(model_events, self.calibration),
                auxiliary_tokens=estimate_message_tokens(self.auxiliary_context, self.calibration,
                                                         image_tokens=self.image_tokens),
                calibration=self.calibration, read_tools=self.read_tools)
            budget = getattr(self.memory, 'last_memory_budget', {}) or {}
            history_allowance, auxiliary_allowance = budget.get('history_allowance'), budget.get('auxiliary_allowance')
        before_trim = self.recalled_memories[:]
        fit_initial_context(self.history, self.recalled_memories, self.auxiliary_context, search_evidence,
                            history_allowance, auxiliary_allowance, self.calibration, self.image_tokens,
                            lambda: self.bound() > self.limit, degrade_photo)
        sources = getattr(self.memory, 'last_context_sources', None)
        sources = sources if isinstance(sources, dict) else {}
        if len(self.recalled_memories) != len(before_trim) and sources:
            retained = {key for msg in self.recalled_memories for key in sources.get(id(msg), ('', ()))[1]}
            self.memory.note_budget_dropped(key for msg in before_trim for key in sources.get(id(msg), ('', ()))[1]
                                            if key not in retained)
        if self.defer_recall and self.memory:
            self.dedup_experience(self.runtime_required)

        def format_usage(components, schema_at):
            usage = [f'{name}≈{estimate_message_tokens(items, self.calibration, image_tokens=self.image_tokens)}'
                     for name, items in components]
            usage.insert(schema_at, f'工具定义≈{math.ceil(request_schema_bytes(self.tool_schema) * self.calibration)}')
            return '、'.join(usage)
        total_est = self.bound()
        if total_est > self.limit and not wider_route(self.payload()):
            usage = format_usage([('系统人设与身份', self.head), ('状态与权限', self.runtime_required),
                                  ('当前消息（含图片）', [self.user])], 1)
            raise TooLong(f'当前输入及必要上下文太长，超过模型上限（上限 {self.limit} tokens，必要估算≈{total_est} tokens）：'
                          + usage + '。已裁剪全部历史与记忆，仍无法容纳；请更换更大输入上限的模型或减少启用的工具。')
        kept, self.trim_note = sum(m['role'] == 'user' for m in self.history), None
        if (len(self.history) < history_count or len(self.recalled_memories) < len(before_trim)) and not trim_noted:
            usage = format_usage([('人设/系统', self.head), ('记忆', self.recalled_memories),
                                  ('运行上下文', [*self.auxiliary_context, *self.runtime_required]),
                                  ('历史', self.history), ('当前消息', [self.user])], 3)
            self.trim_note = (f'（长度估算：本轮只带最近 {kept} 轮原文；分项 tokens：{usage}；'
                              f'上限 {self.limit}。完整聊天仍保存在本机。）')
        self.labels.update({id(m): sources.get(id(m), ('memory.recalled', ()))[0]
                            for m in self.recalled_memories})
        if self.heart_message and self.heart_time and self.history:
            self._place_heart(history_events)
        self.labels.setdefault(id(self.user), 'user')
        self.messages = self.payload()

    def _private_context(self, note, sources, channel, ideas):
        """All entry points share a single dated, private model message."""
        self.heart_message = self.heart_time = self.thought_offer = self.projected_heart = None
        self.thought_sources = sources
        self.heart_projection = 'off'
        if not self.heart_enabled:
            return
        # A cleared note must not revive when the clear rolls out of the visible window.
        self.heart_projection = 'no_recent_note'
        if not (note or ideas):
            return
        if note:
            self.heart_time, self.projected_heart = note['time'], note['text']
        payload = {**(note or {}), **({'ideas': {k: v[1] for k, v in ideas.items()}} if ideas else {})}
        self.heart_projection = 'recent' if note else 'ideas'
        content = PRIVATE_HEART_PREFIX + ' ' + json.dumps(payload, ensure_ascii=False)
        self.heart_message = {'role': 'system', 'content': content}
        self.labels[id(self.heart_message)] = 'memory.heart'
        if ideas:
            self.thought_offer = (channel, content, ideas)

    def _place_heart(self, events):
        """Move the already-budgeted private block into the request copy only."""
        from veil.brain.storage.brain_read import aware_record_time
        source = aware_record_time(self.heart_time)
        position = next((i + 1 for i, m in enumerate(self.history)
                         if (row := events.get(id(m))) and source in (
                             aware_record_time(row.get('heart_note_time')),
                             aware_record_time((row.get('heart_followup') or {}).get('time')))), None)
        if position is None:
            position = next((i for i, m in enumerate(self.history)
                             if (row := events.get(id(m)))
                             and (when := aware_record_time(row.get('time'))) and when > source), None)
        if position is not None:
            self.runtime_required.remove(self.heart_message)
            self.history.insert(position, self.heart_message)

    def diagnostic_modules(self, runtime_context, counts):
        result = [{'label': self.labels.get(id(m), ''), 'chars': context_chars([m])}
                  for m in runtime_context if not is_private_heart(m)]
        if self.heart_projection != 'off':
            result.append({'label': 'memory.heart', 'chars': counts.get('memory.heart', 0),
                           'projection': self.heart_projection})
        return result

    def add_quote_targets(self, messages, rows, index=None):
        ids = [row['message_id'] for row in rows if row.get('message_id') and row.get('persisted')]
        if not ids:
            return None
        block = {'role': 'system', 'content': 'Current user message IDs in order (send_message.reply_to / message_interact): '
                 + ', '.join('chat:' + mid for mid in ids)}
        self.labels[id(block)] = 'quote_targets'
        messages.insert(len(messages) if index is None else index, block)
        return block

    def dedup_experience(self, messages, *, insert_at=None):
        if not self.experience_entries:
            return
        content = self.memory.without_recalled_notes(self.experience_original['content'], self.experience_entries)
        previous = self.experience_message
        index = next((i for i, row in enumerate(messages) if row is previous), insert_at)
        if index is None:
            return
        if messages[index] is previous:
            messages.pop(index)
        self.experience_message = replacement = {'role': 'system', 'content': content} if content else None
        if replacement:
            messages.insert(index, replacement)
            self.labels[id(replacement)] = 'memory.experience'

    def refit_plain_input(self, messages, degrade_photo):
        # A supplement can arrive after the first fit (and even after a paid draft).
        history = [m for m in self.history if not is_private_heart(m)]
        auxiliary_ids = {id(x) for x in self.auxiliary_context} | {id(self.background_message)}
        auxiliary = [m for m in messages if id(m) in auxiliary_ids]
        eligible = {id(m) for m in (*history, *auxiliary)}

        def current():
            keep = {id(m) for m in (*history, *auxiliary)}
            return [m for m in messages if id(m) not in eligible or id(m) in keep]

        fit_initial_context(history, [], auxiliary, {}, None, None, self.calibration, self.image_tokens,
                            lambda: estimate_request_tokens(current(), calibration=self.calibration,
                                                            image_tokens=self.image_tokens) > self.limit,
                            degrade_photo)
        messages[:] = current()
        self._fit_private_context(messages, lambda: estimate_request_tokens(
            messages, calibration=self.calibration, image_tokens=self.image_tokens) > self.limit)
        self.history, self.auxiliary_context = history, auxiliary

    def refresh_input(self, sent_messages, item, *, history, background, recall_id, record_pending):
        self.current_text += '\n' + str(item)
        new_rows = chat_delivery._incoming_rows(getattr(item, 'user_events', None) or [])
        new_ids = [mid for row in new_rows if (mid := row.get('message_id')) and mid not in self.mids]
        self.mids.extend(new_ids)
        if new_ids and self.tool_schema:
            self.rows = chat_delivery._incoming_rows([*self.rows, *new_rows])
            sent_messages[:] = [m for m in sent_messages if m is not self.quote_targets]
            self.quote_targets = self.add_quote_targets(sent_messages, self.rows, len(sent_messages) - 1)
        if new_ids and self.can_capture_relationship:
            self._sync_capture(sent_messages, len(sent_messages) - 1)
        if record_pending and new_ids:
            record_pending(message_ids=self.mids, receipt_message_id=new_ids[-1])
        # Re-evaluate only input-dependent context, not the whole preparation pipeline.
        replaced = {id(m) for m in (*self.recalled_memories, self.background_message) if m is not None}
        sent_messages[:] = [m for m in sent_messages if id(m) not in replaced]
        self.background_message, _ = background_context(background, self.current_text, history)
        if self.background_message:
            self.labels[id(self.background_message)] = 'background'
            sent_messages.insert(len(sent_messages) - 1, self.background_message)
        if self.memory and not self.skip_recall:
            # Same request: replace the staged attempt, not receipts from earlier model steps.
            self.recalled_memories = self._recall(self.current_text, history)
            if self.defer_recall:
                # Reserve the unfiltered recent block: a previously-covered note may return.
                reserved = [m for m in sent_messages if m is not self.experience_message]
                if self.experience_original:
                    reserved.append(self.experience_original)
                space = max(0, self.limit - estimate_request_tokens(
                    reserved, self.tool_schema, self.calibration, image_tokens=self.image_tokens))
                self.recalled_memories = self.memory.finish_recall(
                    space=space, history_tokens=0, protected_tokens=0, auxiliary_tokens=0,
                    calibration=self.calibration, request_id=recall_id,
                    read_tools=self.read_tools)
                self.dedup_experience(sent_messages, insert_at=len(sent_messages) - 1)
            self.bind_recall_request(recall_id)
            self.labels.update({id(m): 'memory.recalled' for m in self.recalled_memories})
            sent_messages[-1:-1] = self.recalled_memories


RAW_DSML_TOOL_CALL = re.compile(
    r'<\s*[|｜]+\s*DSML\s*[|｜]+\s*(?:tool_calls?|function_calls?|invoke|calls)\b', re.IGNORECASE)
RAW_SEND_MESSAGE_TEXT_CALL = re.compile(
    r'(?<![A-Za-z0-9_])send_message\s*[（(]\s*(?:参数\s*[:：]\s*)?'
    # Any parameter may come first: send_message_schema adds voice, file and channel flags.
    r'[A-Za-z_][A-Za-z0-9_]*\s*[:：=]', re.IGNORECASE)
RAW_MESSAGE_BATCH = re.compile(
    r'\A(?=[\s\S]*\[\s*message\s+1\s*\])(?=[\s\S]*\[\s*message\s+2\s*\])'
    r'(?=[\s\S]*\bdone\s*[:：=]\s*(?:true|false)\b)', re.IGNORECASE)


def raw_tool_call_text_format(content, tool_aliases=None):
    """Identify common plain-text serializations of tool calls; never parse or execute them."""
    if not isinstance(content, str):
        return None
    if RAW_DSML_TOOL_CALL.search(content):
        return 'dsml'
    if RAW_SEND_MESSAGE_TEXT_CALL.search(content):
        return 'send_message_arguments'
    send_alias = (tool_aliases or {}).get('send_message')
    if isinstance(send_alias, str) and re.search(r'(?m)^\s*' + re.escape(send_alias) + r'\s*[（(]\s*(?:参数\s*[:：]\s*)?'
                                                 r'[A-Za-z_][A-Za-z0-9_]*\s*[:：=]', content, re.IGNORECASE):
        return 'send_message_arguments'
    return 'numbered_message_batch' if RAW_MESSAGE_BATCH.search(content) else None
