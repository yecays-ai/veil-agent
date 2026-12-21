"""Role-scoped names exposed to the model for the existing tool implementations."""
import copy
import re


TOOL_NAME = re.compile(r'^[A-Za-z0-9_-]{1,64}$')


class AliasSchemas(list):
    def __init__(self, values, aliases):
        super().__init__(values)
        self.aliases = dict(aliases)


def validate_tool_aliases(value):
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError('tool_aliases must be a table of tool names to aliases')
    aliases = {}
    for original, alias in value.items():
        if (not isinstance(original, str) or not TOOL_NAME.fullmatch(original)
                or not isinstance(alias, str) or not TOOL_NAME.fullmatch(alias)):
            raise ValueError('tool aliases must use valid function names')
        if original == alias:
            raise ValueError('a tool alias must differ from its original name')
        aliases[original] = alias
    if len(set(aliases.values())) != len(aliases):
        raise ValueError('tool aliases must be unique within a role')
    if set(aliases.values()) & set(aliases):
        raise ValueError('tool aliases cannot conflict with an original tool name')
    return aliases


def _replace_tool_references(value, aliases):
    if isinstance(value, str):
        for original, alias in sorted(aliases.items(), key=lambda item: -len(item[0])):
            value = re.sub(r'(?<![A-Za-z0-9_/-])(?<!\.[A-Za-z0-9])' + re.escape(original) +
                           r'(?![A-Za-z0-9_-]|\.[A-Za-z0-9])', lambda _: alias, value)
        return value
    if isinstance(value, list):
        return [_replace_tool_references(item, aliases) for item in value]
    if isinstance(value, dict):
        return {key: _replace_tool_references(item, aliases) for key, item in value.items()}
    return value


def _rewrite_descriptions(value, aliases):
    if isinstance(value, list):
        return [_rewrite_descriptions(item, aliases) for item in value]
    if not isinstance(value, dict):
        return value
    result = {}
    for key, item in value.items():
        if key == 'description' and isinstance(item, str):
            result[key] = _replace_tool_references(item, aliases)
        else:
            result[key] = _rewrite_descriptions(item, aliases)
    return result


def _enum_strings(node):
    """Every string an enum in this schema allows: those values are the model's vocabulary, never a tool reference.

    `expand_capability` lists group names both in its description and in its parameter enum. A group name can be
    the same word as an aliased tool (Xiaohongshu), so rewriting the description without this guard would tell the
    model a group name the parameter rejects.
    """
    found = set()
    if isinstance(node, dict):
        enum = node.get('enum')
        if isinstance(enum, list):
            found.update(item for item in enum if isinstance(item, str))
        for item in node.values():
            found.update(_enum_strings(item))
    elif isinstance(node, list):
        for item in node:
            found.update(_enum_strings(item))
    return found


def alias_tool_schemas(schemas, aliases, reserved_names=()):
    """Rename only schemas actually offered and align descriptions and parameter hints."""
    if not aliases:
        return schemas, {}
    schemas = copy.deepcopy(schemas)
    original_names = [schema.get('function', {}).get('name') for schema in schemas]
    original_names = [name for name in original_names if isinstance(name, str)]
    active = {}
    for name in original_names:
        alias_key = name
        if name.startswith('mcp__'):
            pieces = name.split('__', 2)
            if len(pieces) == 3 and pieces[2] in aliases:
                alias_key = pieces[2]
        if alias_key in aliases:
            candidate = aliases[alias_key]
            # MCP tools from separate services may share a short name. Keep
            # subsequent schemas under their service-qualified names.
            if (candidate not in active.values()
                    and candidate not in set(original_names) | set(reserved_names)):
                active[name] = candidate
    for index, schema in enumerate(schemas):
        function = schema.get('function')
        name = function.get('name') if isinstance(function, dict) else None
        references = dict(aliases)
        alias_key = name
        if isinstance(name, str) and name.startswith('mcp__'):
            pieces = name.split('__', 2)
            alias_key = pieces[2] if len(pieces) == 3 else name
        if alias_key in aliases and name not in active:
            references.pop(alias_key, None)
        # An enum value is an identifier the model must pass verbatim; a same-word alias must not rewrite it.
        # This schema's own name still follows the normal rule (its enum entry was updated with the tool name).
        enum_values = _enum_strings(function.get('parameters')) if isinstance(function, dict) else set()
        enum_values.discard(alias_key)
        if enum_values:
            references = {original: alias for original, alias in references.items()
                          if original not in enum_values}
        schema = _rewrite_descriptions(schema, references)
        schemas[index] = schema
        function = schema.get('function')
        if isinstance(function, dict):
            name = function.get('name')
            if name in active:
                function['name'] = active[name]
    return AliasSchemas(schemas, active), active


def canonical_tool_name(aliases, name):
    """Read a recorded alias without making an execution or authorization decision."""
    return {alias: original for original, alias in aliases.items()}.get(name, name)


def resolve_tool_name(name, aliases, active_aliases, available_names):
    """Map a model-facing alias only while its underlying schema is offered."""
    reverse = {alias: original for original, alias in active_aliases.items()}
    if name in reverse:
        original = reverse[name]
        return original if original in available_names else None
    if name in active_aliases or (name in aliases and name not in available_names):
        # Do not let an aliased implementation remain callable by its old name.
        return None
    return name if name in available_names else None


def alias_system_messages(messages, aliases, protected=()):
    """Rewrite program-provided tool references without editing stored chat history.

    `protected` holds identifiers the model must pass verbatim (opened group names): they may be the same word
    as an aliased tool, so the alias must not rewrite them here.
    """
    if not aliases:
        return messages
    hidden = {value for value in protected if isinstance(value, str)}
    references = ({original: alias for original, alias in aliases.items() if original not in hidden}
                  if hidden else aliases)
    output = []
    for index, message in enumerate(messages):
        # The first system message is the character persona; keep its source and wording intact.
        if (index > 0 and message.get('role') == 'system'
                and isinstance(message.get('content'), str)):
            item = dict(message)
            item['content'] = _replace_tool_references(item['content'], references)
            output.append(item)
        else:
            output.append(message)
    return output
