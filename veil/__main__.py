"""CLI entrypoint for local terminal chat (`python -m veil`)."""
import argparse
import sys

from veil.core.agent_types import UserError
from veil.core.budget import ActivityState, Budget
from veil.core.character_config import load_character
from veil.core.model_client import make_model
from veil.chat.session import run_chat
from veil.core.veil_agent import Chat, background_cfg, make_voice, memory_available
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
            budget = Budget(store)
            cfg = load_character(ROOT, args.character)
            budget.autonomy_daily = cfg.autonomy['daily_budget_cny']
            if cfg.glance:
                budget.glance_daily = cfg.glance['daily_budget_cny']
            budget.bind_model_settings(cfg.models)
            if args.cost:
                budget.activity_settings = ActivityState(store.root / cfg.id / 'resident-state.json')
                total, cache, models = budget.cost_lines(cfg.id)
                print(total)
                print(cache)
                print(models or '今天按模型：还没有花费。')
                return 0
            client, model = make_model(ROOT, cfg)
            background_client, background_model = make_model(ROOT, cfg, provider=cfg.background_provider,
                                                             purpose='background')
            voice = make_voice(ROOT, cfg, store, budget)
            use_memory = memory_available(cfg)
            if (cfg.memory and cfg.memory.get('enabled')) and not use_memory:
                print('记忆后台需要先选择 API 模型；请打开设置选择后重启。')
            with client, background_client:
                from veil.tools.tools_agent import FilesystemTools
                from veil.integrations.web_tools import WebTools
                with FilesystemTools(ROOT, cfg, store, web_factory=lambda root, config: WebTools(
                        root, config, budget=budget)) as tools:
                    if use_memory:
                        from veil.brain.memory_agent import Memory
                        with Memory(cfg, store, budget, model) as memory:
                            # Peter's background model judges which memories fit what she just said.
                            memory.attach_recall_judge(background_cfg(cfg), background_model or model, warm=True)
                            from veil.brain.memory_native import NativeMemoryTools, ToolSet
                            tools = ToolSet(tools, NativeMemoryTools(
                                memory, cfg.tools['max_result_bytes'], model=model))
                            run_chat(Chat(cfg, store, budget, model, memory, tools, voice=voice,
                                          background_model=background_model))
                            for notice in memory.notices():
                                print(notice)
                    else:
                        run_chat(Chat(cfg, store, budget, model, tools=tools, voice=voice,
                                      background_model=background_model))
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
