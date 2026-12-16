"""JSON Schema normalization for model providers receiving MCP tools."""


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
