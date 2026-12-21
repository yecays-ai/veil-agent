import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, create_autospec

from veil.autonomy.autonomy import GlanceController
from veil.core.veil_agent import ActivityState, Budget, Store
from veil.windows.desktop_access import desktop_item_names
from veil.windows.windows_observer import WindowsObservationTools


def controller(results, root):
    windows = create_autospec(WindowsObservationTools, instance=True)
    windows.invoke.side_effect = results
    chat = SimpleNamespace(cfg=SimpleNamespace(id='peter', glance={'enabled': True}),
                           store=SimpleNamespace(root=Path(root)), budget=Budget(Store(Path(root))),
                           tools=SimpleNamespace(files=SimpleNamespace(windows_tools=windows)))
    hub = SimpleNamespace(activity=ActivityState(Path(root) / 'resident-state.json'))
    return GlanceController(chat, hub, clock=object())


class GlanceObservationTests(unittest.TestCase):
    def test_glance_only_lists_desktop_files_if_the_desktop_is_really_foreground(self):
        for result, state, application, expected in (
            ('Bare desktop.\n{"application":"desktop"}', '已降级', 'desktop', 'from-peter.md, games/'),
            ('The foreground window is protected.', '已降级', None, 'protected'),
            ('Application identified only.\n{"application":"Game"}', '已降级', 'Game',
             'Application identified only.'),
            ('Window discovery timed out.', '出错', None, 'Window discovery timed out.'),
        ):
            with self.subTest(result=result), tempfile.TemporaryDirectory() as root:
                glance = controller([(result, state, application or '')], root)
                paths = Mock(return_value=(['from-peter.md', 'games/'], False))
                glance.desktop_items = paths
                metadata, observed, error = glance._observe()
                self.assertIsNone(error)
                self.assertEqual((metadata or {}).get('application'), application)
                self.assertIn(expected, observed)
                if application == 'desktop':
                    paths.assert_called_once()
                    self.assertIn('Bare desktop', observed)
                else:
                    paths.assert_not_called()
                    self.assertNotIn('from-peter.md', observed)

    def test_desktop_item_names_lists_names_only(self):
        with tempfile.TemporaryDirectory() as root:
            desktop = Path(root)
            (desktop / 'notes.txt').write_text('private words', encoding='utf-8')
            (desktop / 'desktop.ini').write_text('x', encoding='utf-8')
            (desktop / 'games').mkdir()
            names, more = desktop_item_names(folder_for=lambda _: desktop)
            self.assertEqual(sorted(names), ['games/', 'notes.txt'])
            self.assertFalse(more)
            self.assertEqual(len(desktop_item_names(1, folder_for=lambda _: desktop)[0]), 1)
            self.assertIsNone(desktop_item_names(folder_for=lambda _: desktop / 'missing'))

    def test_unreadable_window_keeps_application_and_title(self):
        header = 'ok\n' + json.dumps({'window_id': 'w1', 'application': 'Steam', 'title': 'Library'})
        with tempfile.TemporaryDirectory() as root:
            glance = controller([(header, '成功', 'Steam'),
                                 ('UI Automation could not read this window.', '出错', 'Steam')], root)
            metadata, observed, error = glance._observe()
        self.assertIsNone(error)
        self.assertEqual(metadata['title'], 'Library')
        self.assertIn('Steam', observed)
        self.assertEqual(glance.chat.tools.files.windows_tools.invoke.call_args_list, [
            call('windows_foreground', {}),
            call('windows_observe', {'window_id': 'w1', 'visual_fallback': 'force'}, should_stop=glance.should_yield),
        ])

    def test_glance_runs_even_when_global_activity_is_paused(self):
        with tempfile.TemporaryDirectory() as root:
            windows = SimpleNamespace(invoke=Mock(return_value=('ok', '成功', 'x')))
            chat = SimpleNamespace(cfg=SimpleNamespace(id='peter', glance={'enabled': True}),
                                   store=SimpleNamespace(root=Path(root)), budget=Budget(Store(Path(root))),
                                   tools=SimpleNamespace(files=SimpleNamespace(windows_tools=windows)))
            hub = SimpleNamespace(activity=ActivityState(Path(root) / 'resident-state.json'),
                                  stopping=False, stopped=False,
                                  autonomy_interrupted=SimpleNamespace(is_set=lambda: False))
            hub.activity = SimpleNamespace(enabled=lambda: False, bind=lambda _chat: None)
            glance = GlanceController(chat, hub, clock=SimpleNamespace(idle_seconds=lambda: 10))
            glance.platform_enabled = True
            glance._enabled = True
            glance.desktop_recent_unlocked = lambda _idle=300: True
            self.assertTrue(glance._desktop_is_open())
            self.assertFalse(glance.should_yield())


if __name__ == '__main__':
    unittest.main()
