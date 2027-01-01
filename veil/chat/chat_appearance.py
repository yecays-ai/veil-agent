"""Temporary, character-authored styles for the shared chat."""
import re
import time

import tinycss2

MAX_CSS = 8192
TOOL = {
    'type': 'function', 'function': {
        'name': 'decorate_chat',
        'description': 'Write your own temporary chat CSS. Call with {} for selectors, theme variables and your current CSS. Send css to replace it (default 15 minutes), empty css or reset=true to clear.',
        'parameters': {'type': 'object', 'properties': {
            'css': {'type': 'string', 'maxLength': MAX_CSS},
            'minutes': {'type': 'integer', 'minimum': 1},
            'reset': {'type': 'boolean'},
        }, 'additionalProperties': False},
    },
}

TARGETS = {
    '[data-chat-backdrop]': 'background above wallpaper, behind chat',
    '.veil-bubble-ai': 'your bubbles',
    '.veil-bubble-user': 'user bubbles',
    '.chat-bubble-content': 'message text',
    '.veil-bubble-translation': 'translation',
    '.veil-quote-block': 'quote',
    '.veil-typing': 'typing indicator',
    '.veil-typing-dots': 'typing dots (use i for individual dots)',
}
GUIDE = '\n'.join(f'{key} = {label}' for key, label in TARGETS.items()) + """
Combine with spaces, > or commas, :hover, :nth-child(), ::before and ::after. [data-chat-scroll] is a parent only.
For one bubble use [data-message-id="ID"] .veil-bubble-ai (omit chat: from ID).
Theme variables: --veil-ink, --veil-accent, --veil-bubble-ai, --veil-bubble-user, --veil-bubble-user-ink, --veil-chat-font-size.
Use gradients, typography, shadows, transforms, @media and @keyframes chat-* freely. No URLs, imports or nested selectors.
"""
_TARGET = '|'.join(map(re.escape, TARGETS))
_STATE = r'(?::(?:hover|active|first-child|last-child|nth-child\([0-9n +\-]+\)))?'
_SELECTOR = re.compile(
    r'(?:\[data-chat-scroll\]\s+)?(?:\[data-message-id="[a-zA-Z0-9_-]{1,100}"\]\s+)?'
    rf'(?:{_TARGET}){_STATE}(?:(?:\s*>\s*|\s+)(?:{_TARGET}|i|p|strong|em|code|pre|span){_STATE})*(?:::(?:before|after))?'
)


def _check_values(tokens):
    for token in tokens:
        if token.type in ('url', 'error') or (token.type == 'function' and token.lower_name in (
                'url', 'src', 'image', 'image-set', '-webkit-image-set', 'attr')):
            raise ValueError('Invalid CSS or external resource. Use local CSS effects only.')
        if token.type == 'function':
            _check_values(token.arguments)
        elif token.type in ('() block', '[] block', '{} block'):
            _check_values(token.content)


def _check_rules(rules, *, frames=False):
    styled = False
    for rule in rules:
        if rule.type not in ('qualified-rule', 'at-rule') or rule.content is None:
            raise ValueError('Expected a CSS rule with a block.')
        _check_values(rule.prelude)
        selector = tinycss2.serialize(rule.prelude).strip()
        if rule.type == 'at-rule':
            animation = rule.lower_at_keyword == 'keyframes' and re.fullmatch(r'chat-[\w-]+', selector)
            if frames or not (animation or rule.lower_at_keyword == 'media'):
                raise ValueError('Only @media and @keyframes with a chat- name are supported.')
            nested = tinycss2.parse_blocks_contents(rule.content, skip_whitespace=True, skip_comments=True)
            _check_rules(nested, frames=bool(animation))
            styled |= not animation
            continue
        for part in selector.split(','):
            if frames:
                if not re.fullmatch(r'from|to|\d+(?:\.\d+)?%', part.strip()):
                    raise ValueError('Use from, to or percentages for keyframes.')
            elif not _SELECTOR.fullmatch(part.strip()):
                raise ValueError(f'Unknown chat selector: {part[:100]}. Call decorate_chat with {{}} for targets.')
        declarations = tinycss2.parse_blocks_contents(rule.content, skip_whitespace=True, skip_comments=True)
        if not declarations or any(d.type != 'declaration' for d in declarations):
            raise ValueError('Use CSS declarations inside each rule, without nested selectors.')
        for declaration in declarations:
            _check_values(declaration.value)
        styled = True
    if not styled:
        raise ValueError('Include at least one style rule.')


def current(chat):
    style = getattr(chat, 'chat_appearance', None)
    return style if style and style['expires_at'] > time.time() else None


def invoke(chat, args):
    name = TOOL['function']['name']
    if args == {}:
        style = current(chat)
        detail = f"Current CSS (expires at Unix time {style['expires_at']:.0f}):\n{style['css']}" if style else 'Current CSS: (none)'
        return GUIDE + detail, '成功', name
    if isinstance(args, dict) and args.get('reset') is False:
        args = {k: v for k, v in args.items() if k != 'reset'}
    if isinstance(args, dict) and (set(args) == {'reset'} and args['reset'] is True
                                   or set(args) == {'css'} and args['css'] == ''):
        with chat.store.mutex:
            chat.chat_appearance = None
        return 'Normal chat appearance restored.', '成功', name
    if not isinstance(args, dict) or args.keys() - {'css', 'minutes'} or not isinstance(args.get('css'), str):
        return 'Use {} to inspect, css to replace, or reset=true to clear.', '被拒绝', name
    css, minutes = args['css'], args.get('minutes', 15)
    if len(css) > MAX_CSS or type(minutes) is not int or minutes < 1:
        return f'Use up to {MAX_CSS} CSS characters and a positive number of minutes.', '被拒绝', name
    try:
        expires_at = time.time() + minutes * 60
        _check_rules(tinycss2.parse_stylesheet(css, skip_whitespace=True, skip_comments=True))
    except (ValueError, RecursionError, OverflowError) as exc:
        return str(exc), '被拒绝', name
    with chat.store.mutex:
        chat.chat_appearance = {'css': css, 'expires_at': expires_at}
    return f'Temporary chat CSS set for {minutes} minutes.', '成功', name
