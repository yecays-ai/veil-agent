"""Pure profile configuration; no storage or rendering dependencies."""
from veil.core.agent_types import UserError

SECTION_BUDGETS = {'facts': 3000, 'growth': 3000, 'relationship': 1500, 'ongoing': 900}
RELATIONSHIP_MAX_CHARS = SECTION_BUDGETS['relationship'] + 200


def resolve_section_budgets(settings):
    if any(f'{k}_max_bytes' in settings for k in SECTION_BUDGETS):
        raise UserError('旧分区预算请一次性迁入 [profile.section_budgets]，不要保留旧键。')
    raw = settings.get('section_budgets', {})
    if not isinstance(raw, dict) or any(type(v) is not int or v <= 0 for k, v in raw.items() if k in SECTION_BUDGETS):
        raise ValueError('section_budgets requires positive integer limits')
    return SECTION_BUDGETS | {k: raw[k] for k in SECTION_BUDGETS if k in raw}



def resolve_evidence_budget(settings):
    value = settings.get('evidence_budget_ms', 1200)
    if type(value) is not int or not 100 <= value <= 10000:
        raise ValueError('profile.evidence_budget_ms must be an integer from 100 to 10000')
    return value


def relationship_settings(profile_cfg):
    profile_cfg = profile_cfg or {}
    raw = profile_cfg.get('relationship_base')
    raw = raw if isinstance(raw, dict) else {}
    size = max(RELATIONSHIP_MAX_CHARS, resolve_section_budgets(profile_cfg)['relationship'] + 200)
    limit = raw.get('max_chars')
    return {'enabled': raw.get('enabled') is not False,
            'max_chars': limit if type(limit) is int and 80 <= limit <= 4000 else size}
