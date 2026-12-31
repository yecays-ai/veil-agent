"""One Chromium per renderer suite, with a fresh context for every page."""
import os
import unittest

from test_chat_send_ui import RENDERER


class RendererTestCase(unittest.TestCase):
    require_chat = False
    launch_args = ()

    @classmethod
    def setUpClass(cls):
        required = os.environ.get('VEIL_REQUIRE_MEMORY_UI') == '1' or (
            cls.require_chat and os.environ.get('VEIL_REQUIRE_CHAT_UI') == '1')
        if not required and not (RENDERER / 'index.html').is_file():
            raise unittest.SkipTest('React renderer not built')
        try:
            from playwright.sync_api import Error, sync_playwright
        except ImportError:
            if required:
                raise
            raise unittest.SkipTest('Playwright not installed') from None
        pw = cls.enterClassContext(sync_playwright())
        try:
            cls.browser = pw.chromium.launch(
                executable_path=os.environ.get('VEIL_CHROMIUM_PATH') or None, args=list(cls.launch_args))
        except Error as exc:
            if not required and "Executable doesn't exist" in str(exc):
                raise unittest.SkipTest('Playwright Chromium not installed') from None
            raise
        cls.addClassCleanup(cls.browser.close)

    def new_page(self, **options):
        page = self.browser.new_page(**options)
        self.addCleanup(page.close)
        return page
