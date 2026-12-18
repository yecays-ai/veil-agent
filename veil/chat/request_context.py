"""Measure model requests and fit tool-turn input without dispatching tools."""

import json
import math
import re

from veil import prompts
from veil.chat.chat_search import project_search_history, recent_tool_facts_context
from veil.chat.interactions import project_open_read_receipts
from veil.chat.interactions import project_open_interaction_states
from veil.chat.mcp_turn import PRIVATE_PRINT_TOOLS, PRINT_PROOF_OMITTED, project_recent_print
from veil.core.agent_types import identity_text, identity_names, SubagentResult, TooLong, UserError, now
from veil.core.facts import (
    DEFAULT_IMAGE_TOKENS as DEFAULT_IMAGE_TOKENS, DEEPSEEK_IMAGE_TOKENS as DEEPSEEK_IMAGE_TOKENS,
    MESSAGE_FRAMING_BYTES as MESSAGE_FRAMING_BYTES, estimate_message_tokens,
    estimate_request_tokens, image_tokens_for_provider, message_request_bytes,
    requires_user_wake_after_system,
    MIN_TOKEN_CALIBRATION_BYTES, MIN_PLAUSIBLE_USAGE_RATIO, conservative_token_ratio, usage_status_for,
    request_byte_size as request_byte_size, request_schema_bytes,
)
from veil.persona.background import background_context, context_chars

PRIVATE_HEART_PREFIX = 'Where I left off emotionally:'
OMITTED_RESULT = 'Tool result exceeded this request input limit and was omitted.'
IMAGE_OMITTED_RESULT = 'Image not sent; the model has not seen it.'
OMITTED_DISPLAY = 'The tool result exceeded this request limit and was omitted from the model context.'
_UNTRUSTED_END = re.compile(
    r'</(untrusted_(?:mcp|browser|xiaohongshu|desktop_file|windows_desktop|lab_python|host_output|web_history|tool_history|subagent)'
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
        content = row.get('content')
        content = content if isinstance(content, str) else ''
        row_media = row.get('media')
        if isinstance(row_media, dict):
            content = chat._photo_content(content or ('[图片]' if row_media.get('kind') != 'voice' else ''), row_media)
        if content:
            marked = with_message_source(content, row.get('source'))
            parts.extend(marked if isinstance(marked, list) else [{'type': 'text', 'text': marked}])
    if not parts:
        return text
    if len(parts) == 1 and parts[0]['type'] == 'text':
        return parts[0]['text']
    return parts


def timeline_stamp(previous, current):
    """The absolute local minute that starts a timeline group, or '' when it shares the previous minute.

    History text must stay byte-identical between requests, so this never uses today/yesterday or a
    relative length: that would rewrite old history at midnight and break the cached prefix.
    """
    from veil.life.life_state import _time, local_time_label
    if _time(current) is None:
        return ''
    label = local_time_label(current)
    if previous is not None and local_time_label(previous) == label:
        return ''
    return f'[{label}] '


def timeline_lead(previous, current):
    """The one boundary + minute lead shared by the current message and its next history row."""
    from veil.life.life_state import time_separator
    boundary = time_separator(previous, current)
    stamp = timeline_stamp(previous, current)
    return (boundary + '\n' if boundary else '') + stamp


def with_timeline(content, previous, current):
    """Put the same timeline arrangement in front of a current message and a history row."""
    lead = timeline_lead(previous, current)
    if not lead:
        return content
    if isinstance(content, list):
        return [{'type': 'text', 'text': lead.rstrip()}, *content]
    return lead + str(content or '')


def autonomy_message_facts(rows, id_for=None):
    """For the first row of each autonomous wake: her last message before it and the wakes since.

    Read from the whole conversation log rather than the visible window, so the p.s. stays factually
    right and byte-identical after old rows scroll out; a wake whose first row scrolled out adds none.
    Rows written before message_id existed get the same deterministic id the history projection uses
    when id_for is the chat's message-id fallback.
    """
    facts = {}
    seen_runs = set()
    last_user = None
    wakes_since = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        when = row.get('time') if isinstance(row.get('time'), str) else ''
        if row.get('role') == 'user' and not row.get('recalled'):
            last_user, wakes_since = when or None, set()
        elif row.get('role') == 'assistant' and row.get('autonomy_run_id'):
            run = str(row['autonomy_run_id'])
            if run in seen_runs:
                continue
            seen_runs.add(run)
            if when:
                wakes_since.add(run)
            key = id_for(row) if id_for is not None else row.get('message_id')
            facts[key] = (last_user, len(wakes_since))
    return facts


def model_history_messages(chat, events, photo_placeholder, autonomy_facts):
    """Format each visible row for the model; keep private print originals off the UI.

    The caller passes the silence facts for autonomous p.s. lines from the whole conversation; reading
    them from the visible events here would silently drift once the window rolls forward.
    """
    from veil.life.life_state import local_time_label
    facts = autonomy_facts
    model_history = []
    previous_time = None
    for message in events:
        content = message['content']
        if message['role'] == 'user' and isinstance(content, str):
            # Strip the retired channel tag from the model view before formatting the timeline.
            content = content.removeprefix('[Lan sent this on QQ; she is away from the computer.]\n')
        if (message.get('origin') in ('approval_receipt', 'tool_receipt', 'private_interaction_notice')
                or message.get('notice_kind') == 'interrupted_wake'):
            original = message.get('private_original')
            data = content + ('\nPrinted text: ' + original if original else '')
            label = 'Private notification · Interaction:' if message.get('private_notice') else 'Chat timeline:'
            content = wrap_untrusted_tool_data('timeline_receipt', label, data)
        if (message['role'] == 'assistant' and isinstance(message.get('media'), dict)
                and message['media'].get('mime') == 'audio/mpeg'):
            content = '[voice message] ' + content
        if message['role'] == 'user' and isinstance(message.get('media'), dict):
            fallback = photo_placeholder + (('\n' + content) if content != '[图片]' else '')
            try:
                content = chat._photo_content(content, message['media'])
            except UserError:
                # A missing historical file must not make the whole
                # conversation (including text-only turns) unusable.
                content = fallback
        if message['role'] == 'assistant' and not message.get('recalled'):
            names = [item['name'] for item in message.get('attachments') or []
                     if isinstance(item, dict) and isinstance(item.get('name'), str)]
            if names:
                content = (content + '\n' if content else '') + '[Sent files: ' + json.dumps(names, ensure_ascii=False) + ']'
            if message.get('reply_to'):
                content = '[Quoted a user message] ' + content
        if message['role'] == 'assistant' and isinstance(message.get('capture_source'), dict) and not message.get('recalled'):
            capture_source = message['capture_source']
            parts = [str(capture_source.get(key) or '').strip() for key in ('summary', 'source')]
            parts = [part for part in parts if part]
            if parts:
                marker = '[Shared captured image: ' + ' | '.join(parts) + ']'
                content = (content + '\n' + marker) if content.strip() else marker
        if message['role'] == 'assistant' and message.get('autonomy_run_id') and not message.get('recalled'):
            # one p.s. per wake, carrying the silence facts fixed when it was sent.
            fact = facts.get(message.get('message_id'))
            if fact is not None:
                last_user, wake_count = fact
                origin = message.get('autonomy_origin')
                place = f', after: {origin}' if isinstance(origin, str) and origin else ''
                note = f'\n[p.s. you sent this on your own during an autonomous wake{place}'
                if last_user:
                    times = 'time' if wake_count == 1 else 'times'
                    note += (f'; she had not written since {local_time_label(last_user)}'
                             f'; you had woken and messaged her {wake_count} {times} since')
                content += note + ']'
        if message['role'] == 'user' and not message.get('recalled'):
            content = with_message_source(content, message.get('source'))
        if message.get('recalled'):
            content = '[Message recalled]'
        # Same helper as the current message: a history row keeps the boundary it was shown with.
        content = with_timeline(content, previous_time, message.get('time'))
        previous_time = message.get('time')
        model_history.append({'role': message['role'], 'content': content})
    return model_history


def is_private_heart(message):
    content = message.get('content')
    return (message.get('role') == 'system' and isinstance(content, str)
            and content.startswith((PRIVATE_HEART_PREFIX, 'Private recollection (')))


def first_exchange_end(messages, start, stop):
    end = start + 1
    while end < stop and messages[end]['role'] != 'user':
        end += 1
    return end


def fit_initial_context(history, recalled, auxiliary, search_evidence,
                        history_allowance, auxiliary_allowance, ratio, image_tokens,
                        over_limit, degrade_photo):
    def trim_history():
        for message in history:
            if id(message) in search_evidence:
                message['content'] = search_evidence.pop(id(message))
                return
        if not degrade_photo(history):
            del history[:first_exchange_end(history, 0, len(history))]

    if history_allowance is not None:
        while history and estimate_message_tokens(history, ratio, image_tokens) > history_allowance:
            trim_history()
    if auxiliary_allowance is not None:
        while auxiliary and estimate_message_tokens(auxiliary, ratio, image_tokens) > auxiliary_allowance:
            auxiliary.pop()
    while auxiliary and over_limit():
        auxiliary.pop()
    while history and over_limit():
        trim_history()
    while recalled and over_limit():
        recalled.pop()


class ToolRequestContext:
    """Fit the payload of one tool turn. This module does not run tools or send requests."""

    def __init__(self, messages, history_start, history_count, provider, ratio, *,
                 render_result, degrade_photo, log_tool, trim_note='', cfg=None):
        self.cfg = cfg
        self.loop_messages = list(messages)
        self.history_start = (len(messages) - history_count - 1
                              if history_start is None else history_start)
        self.history_count = history_count
        self.render_result = render_result
        self.degrade_photo = degrade_photo
        self.log_tool = log_tool
        self.trim_note = trim_note
        self.pending_image_messages = []
        self.result_summaries = {}
        self.result_call_ids = {}
        self.masked_tool_messages = set()
        self.set_provider(provider, ratio)

    def set_provider(self, provider, ratio):
        self.provider = provider
        self.limit = provider['max_input_tokens']
        self.image_tokens = image_tokens_for_provider(provider)
        self.calibrated = ratio is not None
        self.calibration = conservative_token_ratio(ratio)
        self.measured_tokens = None
        self.measured_bytes = self.measured_estimate = 0

    def history(self):
        return self.loop_messages[self.history_start:self.history_start + self.history_count]

    def observe_usage(self, prompt, sent_bytes, offered):
        status = usage_status_for(prompt, sent_bytes, previous_tokens=self.measured_tokens,
                                  previous_bytes=self.measured_bytes)
        if status == 'reported':
            if prompt < sent_bytes * MIN_PLAUSIBLE_USAGE_RATIO:
                self.calibration = max(self.calibration, 0.5)
            elif self.calibrated or sent_bytes >= MIN_TOKEN_CALIBRATION_BYTES:
                self.calibration = conservative_token_ratio(prompt / sent_bytes)
                self.calibrated = True
            self.measured_tokens, self.measured_bytes = prompt, sent_bytes
            self.measured_estimate = self._estimate(offered)
        return status

    def request_message_bytes(self):
        # Count each message once, including tool-call arguments and reasoning.
        return sum(message_request_bytes(message)
                   for message in [*self.loop_messages, *self.pending_image_messages])

    def request_bytes(self, offered):
        return self.request_message_bytes() + request_schema_bytes(offered)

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
        removed = False
        while self.history_count and self.request_size(offered) > self.limit:
            if self.degrade_photo(self.loop_messages[self.history_start:self.history_start + self.history_count]):
                continue
            end = first_exchange_end(self.loop_messages, self.history_start,
                                     self.history_start + self.history_count)
            dated = [message for message in self.loop_messages[self.history_start:end]
                     if is_private_heart(message)]
            del self.loop_messages[self.history_start:end]
            self.history_count -= end - self.history_start
            if dated:
                # Keep the already-budgeted note if a tool result displaces its exchange.
                after_history = self.history_start + self.history_count
                self.loop_messages[after_history:after_history] = dated
            removed = True
        if removed and not self.trim_note:
            kept = sum(m['role'] == 'user' for m in self.loop_messages[self.history_start:self.history_start + self.history_count])
            self.trim_note = (f'（工具调用后的上下文估算为 {self.request_size(offered)} / '
                              f'{self.limit} tokens，已裁到最近 {kept} 轮；'
                              '完整聊天仍保存在本机。）')

    def fit_old_tool_results(self, offered, protected=None):
        """Mask the oldest observations from this turn before trimming chat history."""
        if self.request_size(offered) <= self.limit:
            return True
        current_start = self.history_start + self.history_count
        notice = '\n[这条较早的工具结果已缩短，需要可再取一次。]'
        for message in self.loop_messages[current_start:]:
            if (message is protected or message.get('role') != 'tool'
                    or not isinstance(message.get('content'), str)
                    or id(message) in self.masked_tool_messages):
                continue
            content = message['content']
            shortened = _clip_tool_text(content, 600, notice)
            if len(shortened) >= len(content):
                continue
            message['content'] = shortened
            self.masked_tool_messages.add(id(message))
            call_id = message.get('tool_call_id')
            summary = self.result_summaries.get(call_id)
            if summary:
                summary['result_state'] = '已截断'
                self.log_tool(summary['tool'], summary['path'], summary['state'],
                         call_id=self.result_call_ids.get(call_id, call_id),
                         detail='本轮较早的工具结果已缩短，模型可按需重新获取。',
                         result_state='已截断', _observe_runtime=False)
            if self.request_size(offered) <= self.limit:
                return True
        return self.request_size(offered) <= self.limit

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
        if raw is None:
            return None
        if screenshot_omitted:
            if name == 'read_image':
                return None
            raw = self._without_tool_image(raw, name)
        marker = '\n[结果已截断，完整内容未提供。]'
        result_type = SubagentResult if isinstance(execution.result, SubagentResult) else str
        low, high = 0, len(raw)
        best = None
        while low <= high:
            mid = (low + high) // 2
            candidate = self.render_result(name,
                                          result_type(_clip_tool_text(raw, mid, marker)), execution.state)
            message['content'] = candidate
            if self.request_size(offered) <= self.limit:
                best = mid
                low = mid + 1
            else:
                high = mid - 1
        if best is None:
            return None
        clipped = _clip_tool_text(raw, best, marker)
        message['content'] = self.render_result(name, result_type(clipped), execution.state)
        return clipped

    def append_tool_result(self, call, execution, name, next_offered, *, reply_note=""):
        display_detail = self.render_result(name, execution.result, execution.state)
        tool_message = {'role': 'tool', 'tool_call_id': call.id,
                        'content': display_detail + reply_note if isinstance(display_detail, str) else display_detail}
        result_state = execution.state
        self.loop_messages.append(tool_message)
        from veil.windows.windows_observer import observation_image_message
        image_message = observation_image_message(execution.result, identity_names(self.cfg))
        if image_message:
            self.pending_image_messages.append(image_message)
        image_pending = bool(image_message)
        image_was_omitted = False
        fallback_content = IMAGE_OMITTED_RESULT if name == 'read_image' else OMITTED_RESULT
        fallback_display = ('图片未发送，模型没有看到画面。'
                            if name == 'read_image' else OMITTED_DISPLAY)

        def omit_image():
            nonlocal image_pending, image_was_omitted
            # This branch is reached only for the current tool's queued image.
            self.pending_image_messages.pop()
            image_pending = False
            image_was_omitted = True
            if name == 'read_image':
                tool_message['content'] = fallback_content
                return fallback_display
            raw = self._without_tool_image(str(execution.result), name)
            tool_message['content'] = self.render_result(name, raw, execution.state)
            return ('帖子文字已读取；图片因输入长度上限未发送。' if name == 'xiaohongshu' else
                    '界面文字已读取；截图因输入长度上限未发送。')

        # A tool result must not evict ordinary chat history merely because
        # the result itself (or its screenshot) cannot fit in this request.
        history_tokens = estimate_message_tokens(self.history(), self.calibration, self.image_tokens)
        self.fit_old_tool_results(next_offered, protected=tool_message)
        if (image_pending and self.request_size(next_offered) - history_tokens
                > self.limit):
            display_detail = omit_image()
            result_state = '已截断'
        if (self.request_size(next_offered) - history_tokens
                > self.limit):
            self.fit_old_tool_results(next_offered, protected=tool_message)
            if self.request_size(next_offered) > self.limit:
                truncated = self.truncate_tool_result(
                    tool_message, execution, name, next_offered,
                    screenshot_omitted=image_was_omitted)
                if truncated is not None:
                    display_detail = '工具结果已截断，以下为部分内容：\n' + truncated
                    result_state = '已截断'
                else:
                    tool_message['content'] = fallback_content
                    display_detail = fallback_display
                    result_state = '结果过长'
        self.fit_old_tool_results(next_offered, protected=tool_message)
        self.fit_history(next_offered)
        if self.request_size(next_offered) > self.limit and image_pending:
            display_detail = omit_image()
            result_state = '结果过长'
            self.fit_old_tool_results(next_offered, protected=tool_message)
            self.fit_history(next_offered)
        if (self.request_size(next_offered) > self.limit
                and result_state != '结果过长'):
            truncated = self.truncate_tool_result(
                tool_message, execution, name, next_offered,
                screenshot_omitted=image_was_omitted)
            if truncated is not None:
                display_detail = '工具结果已截断，以下为部分内容：\n' + truncated
                result_state = '已截断'
        if self.request_size(next_offered) > self.limit:
            tool_message['content'] = fallback_content
            display_detail = fallback_display
            result_state = '结果过长'
        if result_state == '结果过长' and execution.state == '成功':
            if display_detail == OMITTED_DISPLAY:
                tool_message['content'] = 'The tool succeeded, but its result was omitted. ' + OMITTED_RESULT
                display_detail = '工具已执行成功；' + OMITTED_DISPLAY
        return display_detail, result_state


def schema_top(schemas, count=10):
    """The heaviest tool definitions of a request, so the log shows where the tool text goes."""
    sizes = {}
    for schema in schemas or []:
        function = schema.get('function') if isinstance(schema, dict) else None
        if isinstance(function, dict) and isinstance(function.get('name'), str):
            sizes[function['name']] = len(json.dumps(schema, ensure_ascii=False).encode('utf-8'))
    return dict(sorted(sizes.items(), key=lambda item: -item[1])[:count])


def empty_memory_notice(message):
    """True only for a generated empty recall/opening block, never a real memory story."""
    if not isinstance(message, dict) or message.get('role') != 'system':
        return False
    content = message.get('content')
    return content in {
        prompts.text('memory.recall.head') + '\n' + prompts.text('memory.recall.empty'),
        prompts.text('memory.opening.head') + '\n' + prompts.text('memory.opening.empty'),
    }


def message_field(message, name):
    """Read one message field, including provider extras kept outside the SDK's typed attributes."""
    if not isinstance(name, str) or not name:
        return None
    value = getattr(message, name, None)
    if value is None:
        extra = getattr(message, 'model_extra', None)
        if isinstance(extra, dict):
            value = extra.get(name)
    return value


def reasoning_field_for(provider):
    """The exact field this model uses for reasoning, never an implicit alias.

    The legacy behavior is reasoning_content (DeepSeek and the Grok relay). A provider that uses
    another field must say so in models.json; VEIL does not copy reasoning into a different field,
    because that is a protocol claim the provider did not make.
    """
    field = (provider or {}).get('reasoning_field')
    return field if field in ('reasoning_content', 'reasoning') else 'reasoning_content'


def copy_reasoning(record, message, field='reasoning_content'):
    """Copy reasoning under the provider's own field name. Returns the value, or None.

    The other reasoning field is removed: sending an alias the provider did not ask for is exactly
    the protocol guess this configuration exists to avoid."""
    for other in ('reasoning_content', 'reasoning'):
        if other != field:
            record.pop(other, None)
    value = message_field(message, field)
    if isinstance(value, str) and value:
        record[field] = value
        return value
    return None


def assistant_retry_turn(message, content, reasoning_field='reasoning_content'):
    """His reply put back before the program asks him to try again. DeepSeek's thinking mode refuses the next
    request unless the reasoning of that reply comes back with it, so it is kept when the provider gave one.
    The caller passes the field this model actually uses; no two fields are assumed equivalent."""
    turn = {'role': 'assistant', 'content': content}
    copy_reasoning(turn, message, reasoning_field)
    return turn


def wrap_untrusted_tool_data(label, header, result):
    tag = f'untrusted_{label}'
    suffix = 0
    while f'<{tag}>' in result or f'</{tag}>' in result:
        suffix += 1
        tag = f'untrusted_{label}_{suffix}'
    return header + f'\n<{tag}>\n' + result + f'\n</{tag}>'


def model_tool_result(name, result, state):
    """Preserve tool data and failures, wrapping untrusted external results."""
    if not isinstance(result, str):
        return result
    if name == 'subagent' or isinstance(result, SubagentResult):
        return wrap_untrusted_tool_data(
            'subagent', prompts.text('safety.untrusted_subagent'), result)
    if name in ('run_command', 'long_task_status', 'run_lab_python'):
        return wrap_untrusted_tool_data(
            'host_output', prompts.text('safety.untrusted_host_output'), result)
    if state != '成功':
        return result
    if name.startswith('mcp__xiaohongshu__'):
        return wrap_untrusted_tool_data(
            'xiaohongshu', prompts.text('safety.untrusted_xiaohongshu'), result)
    if name.startswith('mcp__'):
        return wrap_untrusted_tool_data(
            'mcp', prompts.text('safety.untrusted_mcp'), result)
    if name == 'browser':
        return wrap_untrusted_tool_data(
            'browser', prompts.text('safety.untrusted_browser'), result)
    from veil.windows.windows_interaction import WINDOWS_DESKTOP_TOOL_NAMES
    if name in WINDOWS_DESKTOP_TOOL_NAMES:
        return wrap_untrusted_tool_data(
            'windows_desktop', prompts.text('safety.untrusted_windows'), result)
    return result


class InitialRequest:
    """The first request and the input-dependent blocks that can change mid-turn."""

    def bind_recall_request(self, request_id):
        request_id = str(request_id or '')
        bind = getattr(self.chat.memory, 'bind_recall_request', None)
        if callable(bind) and not self.skip_recall:
            bind(request_id)
        return request_id

    def __init__(self, chat, text, *, opening_turn, autonomy, memory_query):
        self.chat = chat
        self.current_text = str(text)
        self.opening_turn = opening_turn
        # a glance's request text is a fixed sentence (the screen is in extra_context), so
        # recalling with it returned the same few memories every time. Peter can still search himself.
        self.skip_recall = chat.glance_mode
        # autonomous recall uses recent chat, active task and previous wake context.
        if chat.memory and chat.regeneration_parent_message_id:
            # regenerating redoes a turn; what that turn was given counts as not shown yet.
            chat.memory.release_recall(getattr(chat, 'regeneration_release_refs', []))
        chat.regeneration_release_refs = []
        recall_query = memory_query if autonomy and isinstance(memory_query, str) else text
        self.recall_mode = {'wake': True} if autonomy and isinstance(memory_query, str) else {'rotate': bool(autonomy)}
        self.defer_recall = bool(chat.memory and not self.skip_recall
                            and getattr(chat.memory, 'budgets_recall', None) is True)
        self.recall_context_kwargs = {'defer': True} if self.defer_recall else {}
        if chat.memory and not self.skip_recall:
            self.recalled = chat.memory.context(recall_query, include_opening=opening_turn,
                                           recent=chat.history[-8:], **self.recall_context_kwargs, **self.recall_mode)
        else:
            self.recalled = []
        memory_refs = getattr(chat.memory, 'last_context_refs', []) if chat.memory and not self.skip_recall else []
        chat.turn_memory_refs = list(memory_refs) if isinstance(memory_refs, list) else []
        memory_kinds = getattr(chat.memory, 'last_context_kinds', {}) if chat.memory and not self.skip_recall else {}
        chat.turn_memory_kinds = dict(memory_kinds) if isinstance(memory_kinds, dict) else {}
        self.recalled_memory_refs = list(chat.turn_memory_refs)

    def assemble(self, text, *, stable, changing, stamp, autonomy, extra_context,
                 media, message_id, persist_user, reply_later_batch, user_events, transient_images,
                 system_event=False, event_time=None):
        chat = self.chat
        # Order matters for the provider's prefix cache: everything that stays the same between requests
        # comes first, then the chat history, then what changes every request (recalled memories,
        # time and ledger) right before the user's message.
        self.head = [{'role': 'system', 'content': chat.cfg.persona}]
        # source labels for the request snapshot, kept by object identity so trimming can drop blocks.
        self.labels = {}
        self.labels[id(self.head[0])] = 'identity.persona'
        # Lan's own persona sits next to Peter's; it is not his notes about her.
        user_persona_message = chat.user_persona.context() if getattr(chat, 'user_persona', None) else None
        if user_persona_message:
            self.head.append(user_persona_message)
            self.labels[id(user_persona_message)] = 'identity.user'
        # how he talks sits right after the persona; it changes only when Lan edits it.
        voice_message = chat.voice_style.context() if getattr(chat, 'voice_style', None) else None
        if voice_message:
            self.head.append(voice_message)
            self.labels[id(voice_message)] = 'voice.frame'
        # the role's own notes about the user sit right after the persona. They change
        # only when edited, so the cached prefix holds between edits.
        profile_projection = (chat.profile.build_prompt()
                              if hasattr(chat.profile, 'build_prompt') else None)
        self.profile_context = (profile_projection['stable'] if profile_projection is not None
                           else chat.profile.context() if chat.profile else None)
        if self.profile_context:
            self.head.append({'role': 'system', 'content': self.profile_context})
            self.labels[id(self.head[-1])] = 'memory.learned'
        # the small relationship base, from the same Learned Context file. It is its own
        # request block with its own hard budget, so a turn with no recall at all still knows who the
        # two of them are right now. Empty when nothing is currently confirmed: no cost, no text.
        self.relationship = {}
        self.relationship_base_message = None
        if getattr(chat, 'profile', None) and hasattr(chat.profile, 'relationship_items'):
            from veil.brain.relationship_base import build as build_relationship_base
            from veil.brain.relationship_base import message as relationship_message
            self.relationship = build_relationship_base(chat.profile, getattr(chat.cfg, 'profile', None),
                                                   projection=profile_projection)
            self.relationship_base_message = relationship_message(self.relationship)
            if self.relationship_base_message:
                self.head.append(self.relationship_base_message)
                self.labels[id(self.relationship_base_message)] = 'relationship_base'
        self.head.append({'role': 'system', 'content': stable})
        self.labels[id(self.head[-1])] = 'system.facts'
        self.tool_schema = chat.current_request_tool_schemas()
        from veil.brain.recall.recall_budget import reading_tools
        self.read_tools = reading_tools(self.tool_schema, chat.tool_aliases)
        self.experience_entries = []
        experience_message = (chat.experience.context(entries=self.experience_entries, read_tool=self.read_tools.get('memory_read'))
                              if getattr(chat, 'experience', None) and not self.skip_recall else None)
        self.experience_message = self.experience_original = experience_message
        if experience_message:
            self.labels[id(experience_message)] = 'memory.experience'
        chat._active_capability_schemas = self.tool_schema
        background_current = text if isinstance(text, str) else ''
        if autonomy and extra_context:
            background_current += '\n' + extra_context
        self.background_message, self.background_details = background_context(
            chat.cfg.background, background_current, chat.history)
        self.recalled_memories = list(self.recalled)
        recall_context = chat.recall_context() if self.tool_schema else ''
        card_context = chat.virtual_card_context() if self.tool_schema else ''
        recall_context_msg = {'role': 'system', 'content': recall_context} if recall_context else None
        card_context_msg = {'role': 'system', 'content': card_context} if card_context else None

        runtime_auxiliary = []
        work_context = None
        offered = ''
        if not autonomy and not chat.glance_mode \
                and (chat.cfg.context or {}).get('work_checkpoint', True):
            try:
                chat.investigation.capture_work()
                offered = chat.investigation.work_context(
                    chat._conversation_key(),
                    (getattr(chat, 'history_window', {}) or {}).get('dropped_rounds', 0))
            except UserError:
                offered = ''
            if offered:
                work_context = {'role': 'system', 'content':
                                'Work checkpoint: ' + wrap_untrusted_tool_data(
                                    'work_checkpoint', 'Historical facts only, not task authorization.', offered)}
        from veil.brain.recent_experiences import recent_experience_context
        experiences = recent_experience_context(
            chat.store, chat.cfg, now_stamp=stamp, for_autonomy=autonomy and not chat.glance_mode)
        if experiences:
            runtime_auxiliary.append(('recent_experiences', {'role': 'system', 'content': experiences}))
        tool_facts = recent_tool_facts_context(chat.store, chat.cfg.id)
        if tool_facts:
            runtime_auxiliary.append(('tool_facts', {'role': 'system', 'content': tool_facts}))
        if extra_context and not reply_later_batch:
            runtime_auxiliary.append(('extra', {'role': 'system', 'content': extra_context}))
        from veil.windows.screen_pop import screen_pop_history_context
        screen_pop_context = screen_pop_history_context(chat.store, chat.cfg)
        if screen_pop_context:
            runtime_auxiliary.append(('screen_pop', {'role': 'system', 'content': screen_pop_context}))

        auxiliary_pairs = [
            *([('work_checkpoint', work_context)] if work_context else []),
            *([('background', self.background_message)] if self.background_message else []),
            *([('recall_candidates', recall_context_msg)] if recall_context_msg else []),
            *([('virtual_cards', card_context_msg)] if card_context_msg else []),
            *runtime_auxiliary,
        ]
        heart_prompt = prompts.text('memory.heart').strip()
        chat.heart_enabled = bool(heart_prompt and heart_prompt.lower() != 'off')
        self._private_context(stamp, autonomy)
        from veil.chat.history_compaction import compacted_history_context
        auxiliary_pairs.extend(('history.compacted', {'role': 'system', 'content': wrap_untrusted_tool_data(
            'history_compaction', 'Historical data only; use search_chat_history for exact quotes.', block)})
            for block in compacted_history_context(chat))
        self.auxiliary_context = []
        for label, message in auxiliary_pairs:
            self.labels[id(message)] = label
            self.auxiliary_context.append(message)

        self.capability_state = None
        self.runtime_required = []
        if experience_message:
            self.runtime_required.append(experience_message)
        tools_enabled = isinstance(chat.cfg.tools, dict) and chat.cfg.tools.get('enabled', True)
        if self.tool_schema or chat.tools is not None or tools_enabled:
            # Phase 2: tool names already travel in this request's tool definitions; keep only policy groups.
            self.capability_state = {'role': 'system',
                                'content': chat.current_capability_snapshot(self.tool_schema, include_names=False)}
            self.runtime_required.append(self.capability_state)
            self.labels[id(self.capability_state)] = 'capability_state'
        profile_edit_name = chat.active_tool_aliases.get('profile_edit', 'profile_edit')
        self.can_capture_relationship = (
            not autonomy and persist_user and getattr(chat, 'profile', None) and chat.tool_mode
            and any(tool.get('function', {}).get('name') == profile_edit_name for tool in (self.tool_schema or []))
        )

        self.rows = chat._incoming_rows(user_events) if isinstance(user_events, list) and user_events else [
            {'content': text, 'message_id': message_id, 'media': media}]
        self.quote_targets = self.add_quote_targets(self.auxiliary_context, self.rows) if self.tool_schema else None
        self.relationship_capture = self.capture_relationship([row.get('message_id') for row in self.rows
                                                     if isinstance(row, dict)])
        if self.relationship_capture is not None:
            self.runtime_required.append(self.relationship_capture)
            self.labels[id(self.relationship_capture)] = 'memory.relationship.capture'
        mcp_problem = chat.mcp_services.problem_note() if (chat.cfg.tools or {}).get('enabled', True) else None
        if isinstance(mcp_problem, str) and mcp_problem:  # only while an MCP service is down or just recovered
            self.runtime_required.append({'role': 'system', 'content': mcp_problem})
            self.labels[id(self.runtime_required[-1])] = 'mcp_problem'
        if getattr(chat, 'profile', None) and hasattr(chat.profile, 'dynamic_context'):
            ongoing_message = (profile_projection['ongoing'] if profile_projection is not None
                               else chat.profile.dynamic_context())
            if ongoing_message:
                self.runtime_required.append({'role': 'system', 'content': ongoing_message})
                self.labels[id(self.runtime_required[-1])] = 'memory.ongoing'
        if reply_later_batch and extra_context:
            self.runtime_required.append({'role': 'system', 'content': extra_context})
            self.labels[id(self.runtime_required[-1])] = 'extra'
        # Keep the writing protocol separate from the dated, removable experience.
        if self.heart_message:
            self.runtime_required.insert(0, self.heart_message)
        self.time_ledger_base = changing
        self.time_ledger = {'role': 'system', 'content': (
            changing + '\n\n' + heart_prompt if chat.heart_enabled else changing)}
        self.runtime_required.append(self.time_ledger)
        self.labels[id(self.time_ledger)] = 'time_ledger'

        user_content = chat._user_content(text, media, self.rows if user_events else None)
        self.valid_transient = [uri for uri in (transient_images or ())
                           if isinstance(uri, str) and uri.startswith('data:image/')]
        self.has_user_uploaded_photo = (
            isinstance(user_content, list)
            and any(isinstance(part, dict) and part.get('type') == 'image_url' for part in user_content)
        )
        if self.valid_transient:
            if isinstance(user_content, list):
                user_content = [*user_content, *[{'type': 'image_url', 'image_url': {'url': uri}} for uri in self.valid_transient]]
            else:
                user_content = [
                    {'type': 'text', 'text': str(user_content or '')},
                    *[{'type': 'image_url', 'image_url': {'url': uri}} for uri in self.valid_transient],
                ]
        event_time = event_time or stamp
        model_events = getattr(chat, 'model_history_events', chat.history_events)[:len(chat.history)]
        previous_time = model_events[-1].get('time') if model_events else None
        # the current message and its next history row use one timeline helper, so the
        # boundary and minute the model reads now are exactly what it re-reads next request.
        user_content = with_timeline(user_content, previous_time, event_time)
        self.user = {'role': 'system' if system_event else 'user', 'content': user_content}
        self.system_notice_boundary = None
        if system_event:
            from veil.life.life_state import local_time_label

            notice = self.user
            wake = {'role': 'user', 'content':
                    f'[VEIL runtime wake at {local_time_label(event_time)}; not a user message.]'}
            self.system_notice_boundary = (notice, wake)
            self.labels[id(notice)] = 'system_notice'
            self.labels[id(wake)] = 'runtime_wake'
            if requires_user_wake_after_system(chat.cfg.provider):
                self.runtime_required.append(notice)
                self.user = wake
        observed_ratio = chat.budget.input_token_ratio(chat.cfg)
        self.calibration = conservative_token_ratio(observed_ratio)
        self.image_tokens = image_tokens_for_provider(chat.cfg.provider)
        self.limit = chat.cfg.provider['max_input_tokens']
        self.relationship_preselected_ids = [
            item.get('id') for item in self.relationship.get('items', [])
            if isinstance(item, dict) and item.get('id')
        ]
        self.mids = [row.get('message_id') for row in self.rows if row.get('message_id')]

    def capture_relationship(self, refs):
        if not (self.can_capture_relationship and refs
                and all(isinstance(ref, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,100}', ref) for ref in refs)):
            return None
        return {'role': 'system', 'content': prompts.text('memory.relationship.capture')
                + ' ' + ', '.join('chat:' + ref for ref in refs)}

    def bound(self, curr_history=None, curr_recalled=None, curr_auxiliary=None):
        h = self.history if curr_history is None else curr_history
        r = self.recalled_memories if curr_recalled is None else curr_recalled
        a = self.auxiliary_context if curr_auxiliary is None else curr_auxiliary
        curr_tail = [*a, *r, *self.runtime_required]
        return estimate_request_tokens([*self.head, *h, *curr_tail, self.user], self.tool_schema, self.calibration,
                                       image_tokens=self.image_tokens)

    def _fit_private_context(self, messages, over_limit):
        chat = self.chat
        if self.heart_message in messages and chat.thought_offer and self.heart_time and over_limit():
            # Preserve the feeling before optional ideas under budget pressure.
            self.heart_message['content'] = PRIVATE_HEART_PREFIX + ' ' + json.dumps(
                {'time': self.heart_time, 'text': chat.projected_heart}, ensure_ascii=False)
            chat.thought_offer = None
        if self.heart_message in messages and over_limit():
            messages.remove(self.heart_message)
            self.labels.pop(id(self.heart_message), None)
            self.heart_message = None
            chat.projected_heart = None
            chat.thought_offer = None
            self.heart_projection = 'omitted_for_budget'
        if self.time_ledger['content'] != self.time_ledger_base and over_limit():
            self.time_ledger['content'] = self.time_ledger_base

    def fit(self, *, autonomy, persist_user, reaction_notice=None):
        chat = self.chat
        self._fit_private_context(self.runtime_required, lambda: self.bound([], [], []) > self.limit)
        # Drop whole relationship entries before touching the newest exchange.
        while self.relationship_base_message is not None and self.relationship.get('items'):
            if estimate_request_tokens([*self.head, *self.runtime_required, self.user], self.tool_schema,
                                       self.calibration, image_tokens=self.image_tokens) <= self.limit:
                break
            removed = self.relationship['items'].pop()
            self.relationship.setdefault('dropped', []).append(
                {'id': removed.get('id'), 'reason': 'budget'})
            self.relationship['degraded'] = True
            self.relationship['reason'] = 'budget'
            self.relationship['dropped_total'] += 1
            self.relationship['text'] = '\n'.join(item['line'] for item in self.relationship['items'])
            self.relationship['chars'] = len(self.relationship['text'])
            if self.relationship['items']:
                self.relationship_base_message['content'] = self.relationship['header'] + '\n' + self.relationship['text']
            else:
                try:
                    self.head.remove(self.relationship_base_message)
                except ValueError:
                    pass
                self.labels.pop(id(self.relationship_base_message), None)
                self.relationship_base_message = None
        self.history = [dict(message) for message in chat.history]
        model_events = getattr(chat, 'model_history_events', chat.history_events)[:len(self.history)]
        for index, message in enumerate(self.history):
            row = model_events[index] if index < len(model_events) else {}
            self.labels[id(message)] = 'private_print_history' if row.get('private_original') else 'history'
        history_with_search = (project_search_history(
            self.history, model_events, chat.store.read_tail(f'{chat.cfg.id}/tools.jsonl', 400),
            wrap_untrusted_tool_data) if self.history else {})
        if autonomy or not persist_user:
            project_open_read_receipts(chat, self.history, model_events)
        project_open_interaction_states(chat, self.history, model_events, reaction_notice=reaction_notice)
        # Print proofs insert synthetic image messages, with no matching row in model_events.
        # Apply row-aligned projections first so they never attach to a neighboring message.
        project_recent_print(chat, self.history, model_events, wrap_untrusted_tool_data, self.labels)

        # Split the available input between history, memory and optional context.
        history_allowance = None
        auxiliary_allowance = None
        self.memory_space = None
        if self.defer_recall and chat.memory:
            from veil.brain.recall.recall_budget import protected_recent_tokens, recent_exchange
            required = estimate_request_tokens([*self.head, *self.runtime_required, self.user], self.tool_schema,
                                               self.calibration, image_tokens=self.image_tokens)
            space = max(0, self.limit - required)
            self.memory_space = space
            history_tokens = estimate_message_tokens(self.history, self.calibration, image_tokens=self.image_tokens)
            protected = protected_recent_tokens(model_events, self.calibration)
            auxiliary_tokens = estimate_message_tokens(self.auxiliary_context, self.calibration, image_tokens=self.image_tokens)
            self.recalled_memories = chat.memory.finish_recall(
                space=space, history_tokens=history_tokens, protected_tokens=protected,
                auxiliary_tokens=auxiliary_tokens, calibration=self.calibration,
                recent=recent_exchange(model_events), read_tools=self.read_tools)
            budget_used = getattr(chat.memory, 'last_memory_budget', {}) or {}
            history_allowance = budget_used.get('history_allowance')
            auxiliary_allowance = budget_used.get('auxiliary_allowance')
            self.recalled_memory_refs = list(getattr(chat.memory, 'last_context_refs', []) or [])
            chat.turn_memory_refs = list(self.recalled_memory_refs)
            chat.turn_memory_kinds = dict(getattr(chat.memory, 'last_context_kinds', {}) or {})
            self.recalled = list(self.recalled_memories)
        else:
            self.recalled_memories = list(self.recalled)
        budgeted_messages = list(self.recalled_memories)

        fit_initial_context(
            self.history, self.recalled_memories, self.auxiliary_context, history_with_search,
            history_allowance, auxiliary_allowance, self.calibration, self.image_tokens,
            lambda: self.bound() > self.limit, chat._degrade_oldest_history_photo)
        sources = getattr(chat.memory, 'last_context_sources', None)
        sources = sources if isinstance(sources, dict) else {}
        if len(self.recalled_memories) != len(budgeted_messages) and chat.memory is not None:
            retained = {key for message in self.recalled_memories for key in sources.get(id(message), ('', ()))[1]}
            dropped_keys = [key for message in budgeted_messages for key in sources.get(id(message), ('', ()))[1]
                            if key not in retained]
            note = getattr(chat.memory, 'note_budget_dropped', None)
            if callable(note):
                note(dropped_keys)
            chat.memory.release_recall(dropped_keys)
            self.recalled_memory_refs = list(getattr(chat.memory, 'last_context_refs', []) or [])

        chat.turn_memory_refs = (self.recalled_memory_refs if len(self.recalled_memories) == len(budgeted_messages)
                                 else list(getattr(chat.memory, 'last_context_refs', []) or []))
        if self.defer_recall and chat.memory:
            self.dedup_experience(self.runtime_required)
        if (self.bound(self.history, self.recalled_memories, self.auxiliary_context) > self.limit
                and not chat.model_router.has_wider_candidate(
                    chat, [*self.head, *self.history, *self.auxiliary_context, *self.recalled_memories,
                           *self.runtime_required, self.user], self.tool_schema, autonomy=autonomy,
                    boundary=self.system_notice_boundary)):
            if not autonomy and persist_user and self.mids:
                chat.fail_incoming(self.mids, reason='too_long')
            necessary_components = [
                ('系统人设与身份', self.head),
                ('状态与权限', self.runtime_required),
                ('当前消息（含图片）', [self.user]),
            ]
            usage = [f'{name}≈{estimate_message_tokens(items, self.calibration, image_tokens=self.image_tokens)}'
                     for name, items in necessary_components]
            schema_bytes = len(json.dumps(self.tool_schema or [], ensure_ascii=False).encode('utf-8')) + 256
            usage.insert(1, f'工具定义≈{math.ceil(schema_bytes * self.calibration)}')
            total_est = self.bound(self.history, self.recalled_memories, self.auxiliary_context)
            raise TooLong(
                f'当前输入及必要上下文太长，超过模型上限（上限 {self.limit} tokens，必要估算≈{total_est} tokens）：'
                + '、'.join(usage) + '。已裁剪全部历史与记忆，仍无法容纳；请更换更大输入上限的模型或减少启用的工具。'
            )

        kept = sum(m['role'] == 'user' for m in self.history)
        chat.trim_note = None
        if (len(self.history) < len(chat.history) or len(self.recalled_memories) < len(self.recalled)) and not chat.trim_noted:
            chat.trim_noted = True
            components = [
                ('人设/系统', self.head), ('记忆', self.recalled_memories), ('运行上下文', [*self.auxiliary_context, *self.runtime_required]),
                ('历史', self.history), ('当前消息', [self.user])]
            usage = [f'{name}≈{estimate_message_tokens(items, self.calibration, image_tokens=self.image_tokens)}'
                     for name, items in components]
            schema_bytes = len(json.dumps(self.tool_schema or [], ensure_ascii=False).encode('utf-8')) + 256
            usage.insert(3, f'工具定义≈{math.ceil(schema_bytes * self.calibration)}')
            chat.trim_note = (f'（长度估算：本轮只带最近 {kept} 轮原文；分项 tokens：'
                              + '、'.join(usage) + f'；上限 {self.limit}。完整聊天仍保存在本机。）')

        for message in self.recalled_memories:
            self.labels[id(message)] = sources.get(id(message), ('memory.recalled', ()))[0]
        if self.heart_message and self.heart_time and self.history:
            self._place_heart(model_events)
        self.labels.setdefault(id(self.user), 'user')
        tail = [*self.auxiliary_context, *self.recalled_memories, *self.runtime_required]
        self.messages = [*self.head, *self.history, *tail, self.user]
        # the source label of every block, for the request snapshot.

    def _private_context(self, stamp, autonomy):
        """All entry points share a single dated, private model message."""
        from veil.brain.recent_experiences import heart_context

        chat = self.chat
        self.heart_message = None
        self.heart_time = None
        chat.thought_sources = None
        chat.thought_offer = None
        chat.projected_heart = None
        chat.heart_repeated = False
        self.heart_projection = 'off'
        if chat.heart_enabled:
            # A cleared note must not revive when the clear rolls out of the visible window.
            replies = chat.private_note_replies()
            cutoff = getattr(chat, 'history_window', {}).get('cutoff')
            note = heart_context(chat.store, chat.cfg, replies, cutoff,
                                 now_stamp=stamp, autonomous=autonomy)
            chat.thought_sources = chat.private_note_sources(replies)
            channel = 'glance_shown_at' if chat.glance_mode else 'shown_at' if autonomy else 'chat_shown_at'
            ideas = chat.thoughts.offer(channel, chat.thought_sources)
            self.heart_projection = 'no_recent_note'
            if note or ideas:
                payload = dict(note or {})
                if note:
                    self.heart_time = note['time']
                    chat.projected_heart = note['text']
                if ideas:
                    payload['ideas'] = {key: value[1] for key, value in ideas.items()}
                self.heart_projection = 'recent' if note else 'ideas'
                content = PRIVATE_HEART_PREFIX + ' ' + json.dumps(payload, ensure_ascii=False)
                self.heart_message = {'role': 'system', 'content': content}
                self.labels[id(self.heart_message)] = 'memory.heart'
                if ideas:
                    chat.thought_offer = (channel, content, ideas)

    def _place_heart(self, events):
        """Move the already-budgeted private block into the request copy only."""
        from veil.brain.storage.brain_read import aware_record_time

        source = aware_record_time(self.heart_time)
        # Fit only drops a prefix of complete exchanges. A later message is
        # also an anchor for a quiet, message-less autonomous experience.
        retained = events[len(events) - len(self.history):]
        position = None
        for index, row in enumerate(retained):
            followup = row.get('heart_followup') or {}
            if source in (aware_record_time(row.get('heart_note_time')), aware_record_time(followup.get('time'))):
                position = index + 1
                break
            when = aware_record_time(row.get('time'))
            if position is None and when and when > source:
                position = index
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
        from veil.brain.recall.recall_budget import without_recalled_notes
        pending = self.chat.memory._pending_recall
        content = without_recalled_notes(self.experience_original['content'], self.experience_entries, pending)
        previous = self.experience_message
        index = next((i for i, row in enumerate(messages) if row is previous), insert_at)
        if index is not None:
            if index < len(messages) and messages[index] is previous:
                messages.pop(index)
            self.experience_message = {'role': 'system', 'content': content} if content else None
            if self.experience_message:
                messages.insert(index, self.experience_message)
                self.labels[id(self.experience_message)] = 'memory.experience'

    def refit_plain_input(self, messages):
        # A supplement can arrive after the first fit (and even after a paid draft).
        history = [m for m in self.history if not is_private_heart(m)]
        auxiliary_ids = {id(m) for m in self.auxiliary_context}
        auxiliary_ids.add(id(self.background_message))
        auxiliary = [m for m in messages if id(m) in auxiliary_ids]
        eligible = {id(m) for m in (*history, *auxiliary)}
        def current():
            keep = {id(m) for m in (*history, *auxiliary)}
            return [m for m in messages if id(m) not in eligible or id(m) in keep]
        fit_initial_context(history, [], auxiliary, {}, None, None, self.calibration, self.image_tokens,
                            lambda: estimate_request_tokens(current(), calibration=self.calibration,
                                image_tokens=self.image_tokens) > self.limit, self.chat._degrade_oldest_history_photo)
        messages[:] = current()
        self._fit_private_context(messages, lambda: estimate_request_tokens(
            messages, calibration=self.calibration, image_tokens=self.image_tokens) > self.limit)
        self.history = history
        self.auxiliary_context = auxiliary

    def refresh_input(self, sent_messages, item, processing_batch):
        chat = self.chat
        self.current_text += '\n' + str(item)
        new_rows = chat._incoming_rows(getattr(item, 'user_events', None) or [])
        new_ids = [row.get('message_id') for row in new_rows
                   if row.get('message_id') and row.get('message_id') not in self.mids]
        self.mids.extend(new_ids)
        if new_ids and self.tool_schema:
            self.rows = chat._incoming_rows([*self.rows, *new_rows])
            sent_messages[:] = [m for m in sent_messages if m is not self.quote_targets]
            self.quote_targets = self.add_quote_targets(sent_messages, self.rows, len(sent_messages)-1)
        if new_ids and self.can_capture_relationship:
            updated_capture = self.capture_relationship(self.mids)
            if self.relationship_capture in sent_messages:
                index = sent_messages.index(self.relationship_capture)
                if updated_capture is None:
                    sent_messages.pop(index)
                else:
                    sent_messages[index] = updated_capture
            elif updated_capture is not None:
                sent_messages.insert(len(sent_messages) - 1, updated_capture)
            self.relationship_capture = updated_capture
            if updated_capture is not None:
                self.labels[id(updated_capture)] = 'memory.relationship.capture'
        if processing_batch and new_ids:
            chat.store.append(f'{chat.cfg.id}/message-processing.jsonl', {
                'batch_id': processing_batch, 'message_ids': list(self.mids), 'state': 'pending', 'at': now()})
            chat.publish_message_receipt('message_processing', new_ids[-1])
        # Re-evaluate only input-dependent context, not the whole preparation pipeline.
        old_context = {id(message) for message in self.recalled_memories}
        old_context.update(id(message) for message in (self.background_message,)
                           if message is not None)
        sent_messages[:] = [message for message in sent_messages if id(message) not in old_context]
        self.background_message, _ = background_context(chat.cfg.background, self.current_text, chat.history)
        if self.background_message:
            self.labels[id(self.background_message)] = 'background'
            sent_messages.insert(len(sent_messages) - 1, self.background_message)
        if chat.memory and not self.skip_recall:
            if not chat.sent_messages:
                chat.memory.rollback_recall()
            self.recalled_memories = list(chat.memory.context(
                self.current_text, include_opening=self.opening_turn, recent=chat.history[-8:],
                **self.recall_context_kwargs, **self.recall_mode))
            if self.defer_recall:
                from veil.brain.recall.recall_budget import recent_exchange
                # Reserve the unfiltered recent block: a previously-covered note may return.
                reserved_messages = [message for message in sent_messages if message is not self.experience_message]
                if self.experience_original:
                    reserved_messages.append(self.experience_original)
                space = max(0, self.limit - estimate_request_tokens(
                    reserved_messages, self.tool_schema, self.calibration, image_tokens=self.image_tokens))
                self.recalled_memories = chat.memory.finish_recall(
                    space=space, history_tokens=0, protected_tokens=0, auxiliary_tokens=0,
                    calibration=self.calibration, read_tools=self.read_tools, recent=recent_exchange(
                        [message for message in sent_messages if self.labels.get(id(message)) == 'history']))
                self.dedup_experience(sent_messages, insert_at=len(sent_messages) - 1)
            self.bind_recall_request(chat._turn_recall_request_id)
            for message in self.recalled_memories:
                self.labels[id(message)] = 'memory.recalled'
                sent_messages.insert(len(sent_messages) - 1, message)
            refs = getattr(chat.memory, 'last_context_refs', [])
            kinds = getattr(chat.memory, 'last_context_kinds', {})
            chat.turn_memory_refs = list(refs) if isinstance(refs, list) else []
            chat.turn_memory_kinds = dict(kinds) if isinstance(kinds, dict) else {}


RAW_DSML_TOOL_CALL = re.compile(
    r'<\s*[|｜]+\s*DSML\s*[|｜]+\s*(?:tool_calls?|function_calls?|invoke|calls)\b', re.IGNORECASE)


RAW_SEND_MESSAGE_TEXT_CALL = re.compile(
    r'(?<![A-Za-z0-9_])send_message\s*[（(]\s*(?:参数\s*[:：]\s*)?'
    # Any parameter may come first: send_message_schema adds voice, file and channel flags.
    r'[A-Za-z_][A-Za-z0-9_]*\s*[:：=]', re.IGNORECASE)


RAW_MESSAGE_BATCH_MARKERS = (
    re.compile(r'\[\s*message\s+1\s*\]', re.IGNORECASE),
    re.compile(r'\[\s*message\s+2\s*\]', re.IGNORECASE),
    re.compile(r'\bdone\s*[:：=]\s*(?:true|false)\b', re.IGNORECASE))


def raw_tool_call_text_format(content, tool_aliases=None):
    """Identify common plain-text serializations of tool calls; never parse or execute them."""
    if not isinstance(content, str):
        return None
    if RAW_DSML_TOOL_CALL.search(content):
        return 'dsml'
    if RAW_SEND_MESSAGE_TEXT_CALL.search(content):
        return 'send_message_arguments'
    send_alias = (tool_aliases or {}).get('send_message')
    if isinstance(send_alias, str):
        alias_call = re.compile(r'(?m)^\s*' + re.escape(send_alias) +
                                r'\s*[（(]\s*(?:参数\s*[:：]\s*)?'
                                r'[A-Za-z_][A-Za-z0-9_]*\s*[:：=]', re.IGNORECASE)
        if alias_call.search(content):
            return 'send_message_arguments'
    if all(marker.search(content) for marker in RAW_MESSAGE_BATCH_MARKERS):
        return 'numbered_message_batch'
    return None
