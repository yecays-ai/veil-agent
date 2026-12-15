import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from veil.autonomy.autonomy import GlanceController
from veil.core.veil_agent import ActivityState, Budget, Store
from veil.windows.desktop_access import desktop_item_names


def controller(results, root):
    windows = SimpleNamespace(invoke=Mock(side_effect=results))
    chat = SimpleNamespace(cfg=SimpleNamespace(id='peter', glance={'enabled': True}),
                           store=SimpleNamespace(root=Path(root)), budget=Budget(Store(Path(root))),
                           tools=SimpleNamespace(files=SimpleNamespace(windows_tools=windows)))
    hub = SimpleNamespace(activity=ActivityState(Path(root) / 'resident-state.json'))
    return GlanceController(chat, hub, clock=object())


class GlanceObservationTests(unittest.TestCase):
    def test_confirmed_desktop_still_gives_peter_desktop_item_names(self):
        with tempfile.TemporaryDirectory() as root:
            glance = controller([('No application window is in front (bare desktop).\n{"application":"desktop"}',
                                  '已降级', 'desktop')], root)
            glance.desktop_items = lambda: (['from-peter.md', 'games/'], False)
            metadata, observed, error = glance._observe()
        self.assertIsNone(error)
        self.assertEqual(metadata['application'], 'desktop')
        self.assertIn('bare desktop', observed)
        self.assertIn('from-peter.md, games/', observed)

    def test_degraded_foreground_keeps_the_program_reason(self):
        with tempfile.TemporaryDirectory() as root:
            glance = controller([('The foreground window is protected (lock screen, security prompt or '
                                  'password manager); this look was skipped without reading it.',
                                  '已降级', 'windows_foreground')], root)
            glance.desktop_items = lambda: (['from-peter.md'], False)
            metadata, observed, error = glance._observe()
        self.assertIsNone(error)
        self.assertFalse(metadata)
        self.assertIn('protected', observed)
        self.assertNotIn('from-peter.md', observed)

    def test_degraded_app_is_not_reported_as_desktop(self):
        with tempfile.TemporaryDirectory() as root:
            glance = controller([('Application identified only.\n{"application":"Game"}',
                                  '已降级', 'Game')], root)
            glance.desktop_items = lambda: self.fail('No desktop listing for the app')
            metadata, observed, error = glance._observe()
        self.assertIsNone(error)
        self.assertEqual(metadata['application'], 'Game')
        self.assertEqual(observed, 'Application identified only.')

    def test_discovery_error_does_not_invent_a_desktop(self):
        with tempfile.TemporaryDirectory() as root:
            glance = controller([('Window discovery timed out.', '出错', '')], root)
            glance.desktop_items = lambda: self.fail('No desktop listing after discovery failure')
            metadata, observed, error = glance._observe()
        self.assertIsNone(error)
        self.assertIsNone(metadata)
        self.assertEqual(observed, 'Window discovery timed out.')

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
