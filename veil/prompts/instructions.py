"""Read and edit registered instructions and live tool descriptions."""
from datetime import datetime

from veil.core.agent_types import UserError
from veil import prompts
from veil.prompts import registry

TOOL_ID_PREFIX = 'tool.'


def _tool_rows(chat):
    """One row per tool this role offers. Keyed by the canonical tool name, titled as he sees it."""
    from veil.chat.tool_schemas import tool_schemas
    from veil.tools.tool_groups import effective_group

    rows = []
    schemas = tool_schemas(chat, full=True)
    overrides = prompts.tool_overrides()
    for schema in schemas:
        function = schema.get('function') if isinstance(schema, dict) else None
        if not isinstance(function, dict):
            continue
        label = function.get('name')
        if not isinstance(label, str) or not label:
            continue
        if label in registry.TEXT_TOOL_IDS:
            continue  # already listed as its own text entry
        description = function.get('description') or ''
        overridden = label in overrides
        rows.append({
            'id': TOOL_ID_PREFIX + label,
            'title': label,
            'kind_label': '工具说明',
            'site': '工具定义里；' + ('打开对应组时带' if effective_group(label, chat.tool_groups, services=chat.mcp_services) else '每轮都带'),
            'editable': True,
            'overridden': overridden,
            'note': '保存后，下一次请求里的工具说明就是这一版。',
            'text': description,
            'source': ('persona/instructions/ 中保存的自定义说明' if overridden
                       else '工具定义（代码默认）'),
        })
    rows.sort(key=lambda row: row['title'].lower())
    return rows


def page(chat=None):
    store = prompts.store()
    baseline = store.baseline()
    groups = {key: {'id': key, 'title': title, 'entries': []} for key, title in registry.CATEGORIES}
    for entry in registry.ENTRIES:
        groups[entry.category]['entries'].append({
            'id': entry.id, 'title': entry.title, 'site': entry.site, 'note': entry.note,
            'kind_label': '文本', 'editable': entry.editable, **store.status(entry.id, baseline),
        })
    if chat is not None:
        groups['tools']['entries'].extend(_tool_rows(chat))
    return {'generated_at': datetime.now().astimezone().isoformat(timespec='seconds'),
            'categories': list(groups.values())}


def save_page(chat, body):
    """Replace one instruction's text whole, then return the refreshed page."""
    if not isinstance(body, dict):
        raise UserError('请求格式不对。')
    entry_id, text = body.get('id'), body.get('text')
    if not isinstance(entry_id, str) or not entry_id:
        raise UserError('缺少条目编号。')
    target = prompts.store()
    if entry_id.startswith(TOOL_ID_PREFIX) and entry_id not in registry.BY_ID:
        if chat is None or entry_id not in {row['id'] for row in _tool_rows(chat)}:
            raise UserError('当前没有该工具。')
        target = prompts.tools()
        entry_id = entry_id[len(TOOL_ID_PREFIX):]
    if body.get('action') == 'reset':
        target.reset(entry_id)
    elif isinstance(text, str):
        target.save(entry_id, text)
    else:
        raise UserError('内容必须是文字。')
    return {'page': page(chat)}
