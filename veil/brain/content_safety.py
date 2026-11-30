"""Content checks that remain hard boundaries for memory and experience data."""
import json


def contains_secret(*values):
    """Use the shared activity matcher without its truncation or redaction."""
    from veil.brain.experience_memory import SECRET
    from veil.core.veil_agent import (
        NATURAL_API_KEY_VALUE, OPAQUE_ACTIVITY_TOKEN, SENSITIVE_ACTIVITY_VALUE,
        _sensitive_activity_key,
    )

    def matches(value):
        if isinstance(value, dict):
            return any(_sensitive_activity_key(k) or matches(k) or matches(v)
                       for k, v in value.items())
        if isinstance(value, (list, tuple)):
            return any(matches(v) for v in value)
        if not isinstance(value, str):
            return False
        if any(pattern.search(value) for pattern in (
                SECRET, SENSITIVE_ACTIVITY_VALUE, NATURAL_API_KEY_VALUE, OPAQUE_ACTIVITY_TOKEN)):
            return True
        if value.lstrip().startswith(('{', '[')):
            try:
                return matches(json.loads(value))
            except ValueError:
                pass
        return False

    return any(matches(value) for value in values)
