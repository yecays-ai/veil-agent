"""Background memory settings and minimal persistent Dream state."""
import json
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from veil.brain.storage.primitives import event_clock_time as _parse_dt  # noqa: F401
from veil.brain.storage.primitives import load_json_dict

EXPERIENCE_DEFAULTS = {
    'enabled': False, 'min_chars': 3000, 'floor_chars': 200, 'idle_minutes': 30,
    'day_end': '23:30', 'day_end_idle_minutes': 10, 'daily_budget_cny': Decimal('1'),
    'recent_days': 3, 'recent_chars': 1500,
}


def load_experience_settings(raw):
    """Validated [memory.experience] table; unknown keys are refused."""
    settings = dict(EXPERIENCE_DEFAULTS)
    if raw is None:
        return settings
    if not isinstance(raw, dict) or set(raw) - set(EXPERIENCE_DEFAULTS):
        raise ValueError('memory.experience has unknown keys')
    for key, value in raw.items():
        if key == 'enabled':
            if type(value) is not bool:
                raise ValueError('memory.experience.enabled must be boolean')
        elif key == 'day_end':
            datetime.strptime(value, '%H:%M')
        elif key == 'daily_budget_cny':
            value = Decimal(str(value))
            if not value.is_finite() or value < 0:
                raise ValueError('memory.experience.daily_budget_cny must not be negative')
        elif type(value) is not int or value < 0:
            raise ValueError(f'memory.experience.{key} must be a whole number')
        settings[key] = value
    return settings


def experience_cap(store, path, fallback):
    full = store.root / path
    try:
        state = json.loads(full.read_text(encoding='utf-8'))
        if not isinstance(state, dict):
            return Decimal(0)
        if type(state.get('enabled')) is bool and 'daily_budget_cny' not in state:
            return fallback
        cap = Decimal(str(state['daily_budget_cny']))
        return cap if cap.is_finite() and 0 <= cap <= 1000 else Decimal(0)
    except FileNotFoundError:
        return fallback
    except (OSError, ValueError, TypeError, KeyError, ArithmeticError):
        return Decimal(0)


DEFAULTS = {'enabled': False, 'interval_hours': 24}
DREAM_WINDOW = timedelta(hours=8)


def _validate_value(key, value):
    if key == 'enabled':
        return value if type(value) is bool else None
    if key == 'interval_hours' and type(value) is int and 1 <= value <= 168:
        return value
    return None


def _stored_settings(raw):
    settings = {k: v for k in DEFAULTS if k in raw and (v := _validate_value(k, raw[k])) is not None}
    if raw.get('daily_budget_cny') == 0:  # Legacy zero was an explicit pause.
        settings['enabled'] = False
    return settings


def settings_from(overrides):
    return {**DEFAULTS, **_stored_settings(overrides or {})}


def settings_snapshot(store, role):
    root = getattr(store, 'root', None)
    raw = load_json_dict(Path(root) / role / 'cognitive-consolidation.json', {}) if root and role else {}
    rev = raw.get('_revision')
    return _stored_settings(raw), rev if type(rev) is int and rev >= 1 else 1


def load_persisted(store, role):
    return settings_snapshot(store, role)[0]


def update_settings(store, role, values, expected_revision):
    current, revision = settings_snapshot(store, role)
    if expected_revision is not None and int(expected_revision) != revision:
        return {'ok': False, 'error': '配置已在其他窗口被更新，请刷新后再保存。',
                'status_code': 409, 'settings_revision': revision, 'settings': {**DEFAULTS, **current}}
    updates, rejected = {}, {}
    for key, value in (values or {}).items():
        if key not in DEFAULTS:
            rejected[key] = 'unknown'
        elif (validated := _validate_value(key, value)) is None:
            rejected[key] = 'invalid'
        else:
            updates[key] = validated
    revision += bool(updates)
    merged = {**current, **updates}
    path = f'{role}/cognitive-consolidation.json'
    store.replace(path, {**merged, '_revision': revision})
    return {'ok': True, 'settings': {**DEFAULTS, **merged}, 'settings_revision': revision,
            'updated': updates, 'rejected': rejected, 'persistence_path': path}


def load_state(path):
    raw = load_json_dict(path, {})
    state = {
        'version': 1,
        'processed_memories': {},
        'processed_autonomy': {},
        'last_run_at': '',
        'last_success_at': '',
        'last_run_id': '',
        'last_status': 'never',
        'last_reason': '',
        'skip_night': '',
        'experience_candidates': [],
    }
    for key, default in state.items():
        value = raw.get(key)
        if type(value) is type(default):
            state[key] = value
    return state
