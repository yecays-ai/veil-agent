"""Read and edit registered instructions and live tool descriptions."""
from datetime import datetime

from veil import prompts
from veil.core.agent_types import UserError, check_text_conflict
from veil.prompts import registry

TOOL_ID_PREFIX = 'tool.'


def _tool_rows(chat, store=None):
    """One row per tool this role offers, keyed by canonical tool name."""
    from veil.chat.tool_schemas import tool_schemas
    from veil.tools.tool_groups import effective_group

    store, overrides = store or prompts.store(chat), prompts.tool_overrides(chat)
    rows = []
    for schema in tool_schemas(chat, full=True):
        fn = schema.get('function') if isinstance(schema, dict) else None
        label = fn.get('name') if isinstance(fn, dict) else None
        if not isinstance(label, str) or not label or label in registry.TEXT_TOOL_IDS:
            continue
        rows.append({
            'id': TOOL_ID_PREFIX + label, 'title': label, 'kind_label': '工具说明', 'editable': True,
            'site': '工具定义里；' + ('打开对应组时带' if effective_group(label, chat.tool_groups, services=chat.mcp_services) else '每轮都带'),
            'overridden': label in overrides, 'note': '保存后，下一次请求里的工具说明就是这一版。',
            'text': fn.get('description') or '', 'source': store.tool_source_label(label),
        })
    return sorted(rows, key=lambda row: row['title'].lower())


def page(chat=None):
    with prompts.scoped(chat) as store:
        baseline = store.baseline()
        groups = {key: {'id': key, 'title': title, 'entries': []} for key, title in registry.CATEGORIES}
        for e in registry.ENTRIES:
            groups[e.category]['entries'].append({
                'id': e.id, 'title': e.title, 'site': e.site, 'note': e.note,
                'kind_label': '文本', 'editable': e.editable, **store.status(e.id, baseline),
            })
        if chat is not None:
            groups['tools']['entries'].extend(_tool_rows(chat, store))
        return {'generated_at': datetime.now().astimezone().isoformat(timespec='seconds'), 'categories': list(groups.values())}


def save_page(chat, body):
    """Replace or reset one instruction or tool description, then return the refreshed page."""
    if not isinstance(body, dict):
        raise UserError('请求格式不对。')
    entry_id, text, reset = body.get('id'), body.get('text'), body.get('action') == 'reset'
    if not isinstance(entry_id, str) or not entry_id:
        raise UserError('缺少条目编号。')
    with prompts.scoped(chat) as store, store.lock:
        previous = body.get('previous_text')
        if entry_id.startswith(TOOL_ID_PREFIX) and entry_id not in registry.BY_ID:
            row = next((r for r in _tool_rows(chat, store) if r['id'] == entry_id), None) if chat else None
            if row is None:
                raise UserError('当前没有该工具。')
            check_text_conflict(row['text'], previous, '工具说明', None if reset else text)
            name = entry_id[len(TOOL_ID_PREFIX):]
            store.reset_tool(name) if reset else store.save_tool(name, text)
        else:
            registry.get(entry_id)
            check_text_conflict(store.text(entry_id), previous, '指令', None if reset else text)
            store.reset(entry_id) if reset else store.save(entry_id, text)
        return {'page': page(chat)}
