"""Read a complete answer, never an example object embedded in planning text."""
import json


def parse_json_object(output):
    if not isinstance(output, str):
        return None
    text = output.strip()
    if text.startswith('```') and text.endswith('```'):
        text = text.partition('\n')[2][:-3]
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None
