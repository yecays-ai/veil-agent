"""Save Lan's GitHub token into her secrets folder (hidden input; the token is never printed or logged)."""
from veil.core.character_config import identity_text
import getpass
import shutil
import sys
from pathlib import Path

from veil.system.maintenance import TOKEN_FILE_NAME, TOKEN_PATTERN
from veil.paths import PROJECT_ROOT as ROOT


def main():
    target = ROOT.parent.parent / 'secrets' / TOKEN_FILE_NAME
    print(identity_text('GitHub token setup for {character_name}', None))
    print('Target file:', target)
    print('gh (GitHub CLI):', shutil.which('gh') or 'NOT FOUND - run: winget install GitHub.cli')
    token = getpass.getpass('Paste the token (input is hidden), then press Enter: ').strip()
    if not TOKEN_PATTERN.fullmatch(token):
        print('That does not look like a GitHub token (it starts with github_pat_ or ghp_). Nothing was saved.')
        return 1
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(token + '\n', encoding='utf-8')
    print(identity_text('Saved. Restart {character_name} for it to take effect.', None))
    return 0


if __name__ == '__main__':
    try:
        code = main()
    except Exception as exc:  # the window must stay open so the error can be read
        print('Failed:', type(exc).__name__, exc)
        code = 1
    input('Press Enter to close.')
    sys.exit(code)
