"""Tolerant parser for model responses that must contain a JSON object."""
import json


def parse_json_object(output):
    if not isinstance(output, str):
        return None
    try:
        return json.loads(output)
    except ValueError:
        pass
    first = None
    start = output.find('{')
    while start != -1:
        try:
            value, _ = json.JSONDecoder().raw_decode(output[start:])
        except ValueError:
            start = output.find('{', start + 1)
            continue
        if isinstance(value, dict):
            if 'operations' in value:
                return value
            first = first or value
        start = output.find('{', start + 1)
    return first
