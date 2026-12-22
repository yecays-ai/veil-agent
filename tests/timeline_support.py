"""Shared assertions for the model-facing timeline (ticket 597).

The model copy of a chat row starts with an absolute local minute, e.g. ``[2026-12-11 09:13]``.
Tests that assert on what Peter actually said should strip that marker instead of hard-coding it:
CI runs in UTC while a developer machine may run in +08:00, so the minute text is machine-dependent.
"""
import re

_MINUTE = re.compile(r'^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}\]\s?')
_MINUTE_ONLY = re.compile(r'^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}\]$')


def without_time(content):
    """The row text without the leading local minute (leaves rows that never had one untouched)."""
    return _MINUTE.sub('', str(content))


_BOUNDARY = re.compile(r'^— [^\n]* —\n')


def timeline_payload(content):
    """The row payload without a leading time boundary and without the local minute."""
    return without_time(_BOUNDARY.sub('', str(content)))


def timeline_texts(content):
    """Text parts of a list message without the standalone local-minute part."""
    if not isinstance(content, list):
        return without_time(content)
    return [without_time(part.get('text', '')) for part in content
            if isinstance(part, dict) and part.get('type') == 'text'
            and not _MINUTE_ONLY.match(str(part.get('text', '')))]


def historical_user_receipt(store, character, request_id, call_id, outcome, evidence):
    """Write a historical receipt fixture; the application no longer offers manual verification."""
    from veil.core.agent_types import now

    ledger = f'{character}/tools.jsonl'
    row = next(row for row in reversed(store.read(ledger))
               if row.get('request_id') == request_id and row.get('call_id') == call_id)
    store.append(ledger, {**row, 'state': '已核实执行' if outcome == 'executed' else '已核实未执行',
                          'fact_status': 'verified_' + outcome, 'verified_by': 'user',
                          'detail': evidence, 'time': now()})
