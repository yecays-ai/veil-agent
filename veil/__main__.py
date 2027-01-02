"""CLI entrypoint for local terminal chat (`python -m veil`)."""
import argparse
import sys

from veil.chat.session import run_chat
from veil.core.agent_types import UserError
from veil.core.budget import ActivityState
from veil.core.veil_agent import load_chat_profile, prepare_chat
from veil.paths import PROJECT_ROOT as ROOT
from veil.system.ledger_recovery import Store


def main():
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser(description='VEIL 本机文字聊天')
    parser.add_argument('--character', default='peter')
    parser.add_argument('--cost', action='store_true')
    args = parser.parse_args()
    try:
        store = Store(ROOT / 'data')
        with store.lock():
            cfg, budget = load_chat_profile(ROOT, store, args.character)
            if args.cost:
                budget.activity_settings = ActivityState(store.root / cfg.id / 'resident-state.json')
                total, cache, models = budget.cost_lines(cfg.id)
                print(total)
                print(cache)
                print(models or '今天按模型：还没有花费。')
                return 0
            connect, use_memory = prepare_chat(ROOT, cfg, store, budget)
            if (cfg.memory and cfg.memory.get('enabled')) and not use_memory:
                print('尚未选择聊天模型，长期记忆暂未启动。请在设置里选择模型后重启。')
            from veil import prompts
            with connect() as chat:
                prompts.set_default_store(chat.prompts)
                try:
                    run_chat(chat)
                finally:
                    prompts.set_default_store(None)
        return 0
    except UserError as exc:
        print(str(exc))
    except ImportError:
        print('缺少运行依赖，请先按 README 完成安装。')
    except (OSError, UnicodeError):
        print('本机文件无法读写，已停止；请检查磁盘空间和文件权限。')
    except (KeyboardInterrupt, EOFError):
        print('\n已退出。')
        return 0
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
