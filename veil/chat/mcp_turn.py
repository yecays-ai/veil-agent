"""Invoke MCP inside a chat turn, including private printer proofs and receipts."""
import base64

from veil.core.agent_types import UserError


PRIVATE_PRINT_TOOLS = frozenset('mcp__printer__' + name for name in (
    'preview_note', 'preview_image', 'read_print'))
PRINT_PROOF_OMITTED = 'The printer proof image was not delivered. Request a new preview before printing.'


def printer_image_result(text, blocks):
    from veil.chat.attachment_utils import CaptureToolResult, decode_image_data_uri

    for block in blocks:
        if getattr(block, 'type', None) == 'image' and block.mimeType == 'image/png':
            uri = 'data:image/png;base64,' + block.data
            if decode_image_data_uri(uri) is not None:
                return CaptureToolResult(text, image_data_uris=[uri], image_prompt='Private printer proof.')
    raise RuntimeError('No usable printer proof image was returned.')


def preview_args(args, reader):
    path = args.get("file")
    if not isinstance(path, str) or not path.strip() or not callable(reader):
        raise ValueError("Use a PNG or JPEG file in your Lab.")
    try:
        image = reader(path)
    except (UserError, OSError, ValueError) as error:
        raise ValueError("Could not read that image from the Lab.") from error
    if image["mime"] not in {"image/png", "image/jpeg"}:
        raise ValueError("Use PNG or JPEG for printing.")
    return {**args, "file": base64.b64encode(image["data"]).decode("ascii")}


def invoke_mcp(self, name, args, request_id, tool_call_id, autonomy):
    if not (self.cfg.tools or {}).get('enabled', True) or (self.cfg.tools or {}).get('max_steps', 1) <= 1:
        return 'MCP tools are unavailable for this role.', '被拒绝', name
    target = self.long_tasks.checkpoint_target(name, args, name)
    checkpoint_needed = self.mcp_services.needs_checkpoint(name)
    blocked, checkpoint_started = (self.long_tasks.before_tool(
        name, target, autonomy, args) if checkpoint_needed else (None, False))
    if blocked:
        result, state, summary = blocked, '被拒绝', name
    else:
        should_stop = lambda: (self.user_stop.is_set() or bool(
            autonomy and self.autonomy_should_yield and self.autonomy_should_yield()))
        forward = args
        if name == 'mcp__printer__preview_image':
            try:
                forward = preview_args(args, self.attachment_reader)
            except ValueError as exc:
                forward = None
                result, state, summary = str(exc), '被拒绝', name
        if forward is not None:
            result, state, summary = self.mcp_services.invoke(
                name, forward, self.approval, should_stop=should_stop)
        if state == '出错' and '执行结果未知' in str(result):
            state = '结果未知'
        if checkpoint_started:
            self.long_tasks.finish_tool(name, target, state, result)
    if name not in PRIVATE_PRINT_TOOLS:
        self.long_tasks.observe_tool_result(name, target, state, result)
    if name == 'mcp__printer__submit_print' and state == '成功':
        try:
            notice = self._deliver_message(
                {'text': '🖨️ 已提交一次打印。'}, '', request_id, tool_call_id,
                None, print_receipt=True)
            recorded = notice[1] in ('成功', '已存在')
        except (OSError, ValueError, UserError):
            recorded = False
        if not recorded:
            result = str(result) + '\n打印已提交，但聊天通知未写入；不要重打。'
    return result, state, summary
