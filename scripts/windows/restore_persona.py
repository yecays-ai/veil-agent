"""Offline role persona restore using the same version engine as the desktop."""
import argparse
import sys
from pathlib import Path

from veil.core.agent_types import UserError
from veil.core.character_config import character_document
from veil.paths import atomic_write_bytes
from veil.persona.persona_versions import list_versions, snapshot, versions_dir


def restore_cli():
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser(description='恢复任一角色的人设历史版本（先退出运行中的角色）')
    parser.add_argument('role', nargs='?', default='peter')
    parser.add_argument('--pick', type=int)
    args = parser.parse_args()
    try:
        _, path = character_document(Path.cwd(), args.role)
        versions = list_versions(path)
        if not versions:
            raise ValueError('No saved persona versions.')
        for i, item in enumerate(versions, 1):
            print(f'{i}. {item.name}')
        choice = args.pick if args.pick is not None else input('选择版本编号，回车取消：').strip()
        if choice == '':
            return 0
        index = int(choice) - 1
        if not 0 <= index < len(versions):
            raise ValueError('没有这个版本。')
        selected = versions[index]
        if not selected.resolve().is_relative_to(versions_dir(path).resolve()):
            raise ValueError('历史版本路径无效。')
        data = selected.read_bytes()
        if not data.decode('utf-8-sig').strip():
            raise ValueError('不能恢复空人设。')
        snapshot(path, required=True)
        atomic_write_bytes(path, data, mode=None)
        print(f'已恢复 {args.role} 的人设：{selected.name}')
        return 0
    except (OSError, ValueError, UserError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(restore_cli())
