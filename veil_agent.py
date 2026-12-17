"""Compatibility entrypoint kept at repository root for legacy CLI commands."""
from veil.__main__ import main

if __name__ == '__main__':
    raise SystemExit(main())
