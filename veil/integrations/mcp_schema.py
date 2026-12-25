"""MCP tool schemas exposed to model providers."""
from veil.integrations.mcp_local import CHROME_BRIDGE_SERVICE
from veil.integrations.mcp_policy import GITHUB_SERVICE, GITHUB_WORK_TOOLS


def normalize_schema(schema):
    """Normalize MCP JSON Schema so strict providers accept nullable fields."""
    if not isinstance(schema, dict):
        return schema
    node = {key: value for key, value in schema.items() if key != '$schema'}
    for key in ('anyOf', 'oneOf'):
        variants = node.get(key)
        if not isinstance(variants, list):
            continue
        # The relay rejects a missing outer type for T|null. Don't discard
        # legal alternatives when the schema really is a union.
        typed = [v for v in variants if isinstance(v, dict)
                 and isinstance(v.get('type'), str) and v['type'] != 'null']
        if 'type' not in node and len(variants) == 2 and {'type': 'null'} in variants and len(typed) == 1:
            node.pop(key)
            node = {**normalize_schema(typed[0]), **node, 'nullable': True}
        else:
            node[key] = [normalize_schema(v) for v in variants]
    for field in ('properties', '$defs', 'definitions', 'patternProperties', 'dependentSchemas', 'dependencies'):
        if isinstance(node.get(field), dict):
            node[field] = {k: normalize_schema(v) for k, v in node[field].items()}
    for field in ('items', 'prefixItems', 'allOf'):
        if isinstance(node.get(field), list):
            node[field] = [normalize_schema(v) for v in node[field]]
    for field in ('items', 'additionalItems', 'additionalProperties', 'unevaluatedProperties',
                  'unevaluatedItems', 'propertyNames', 'contains', 'not', 'if', 'then', 'else', 'contentSchema'):
        if isinstance(node.get(field), dict):
            node[field] = normalize_schema(node[field])
    return node


def model_schema(service, tool, github_work):
    params = normalize_schema(tool.inputSchema)
    if service['id'] == 'galatea_garden' and tool.name == 'get_thread':
        params = {**params, 'properties': {
            **(params.get('properties') or {}),
            'capture': {'type': 'boolean', 'description': 'true to render a clean visual snapshot of this thread (or capture_floor) and return a temporary capture_ref for send_message.'},
            'capture_floor': {'type': 'integer', 'minimum': 1, 'description': 'Optional floor number in this thread to capture instead of the opening view.'},
        }}
    description = str(tool.description or tool.name)[:500]
    if service.get('managed') == GITHUB_SERVICE and github_work:
        repo, prefix, default = github_work
        if tool.name in GITHUB_WORK_TOOLS:
            description += f' Direct in {repo} on your {prefix}<short-slug> branch, based on {default}.'
            if tool.name == 'push_files':
                description += ' Creates the branch if missing, in the same call.'
            elif tool.name == 'create_pull_request':
                description += ' Use that branch as head; leave merging to the owner.'
        elif {'owner', 'repo'} <= (params.get('properties') or {}).keys():
            description += f' Local checkout: {repo}.'
    elif service.get('managed') == CHROME_BRIDGE_SERVICE and tool.name == 'browser_click':
        params = {**params, 'properties': {**(params.get('properties') or {}), 'text': {'type': 'string', 'description': 'Click unique exact visible text when no ref is available.'}}}
        description += ' Prefer exact visible text for custom controls instead of JavaScript. Click already returns a new snapshot.'
    elif service.get('managed') == CHROME_BRIDGE_SERVICE and tool.name == 'browser_evaluate':
        description += ' For custom players, target the first video with `HTMLMediaElement.prototype.play.call(document.querySelector("video"))` (also pause or audio).'
    return description, params
