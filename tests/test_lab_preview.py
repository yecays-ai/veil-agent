import base64
import os
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import ANY, Mock, patch

from tests.chat_fixture import (
    _model_script,
    _text_message,
    _tool_message,
    write_chat_character,
)
from veil.core.agent_types import RequestFailed
from veil.core.model_client import ProviderHTTPError
from veil.core.model_request import is_image_input_rejection
from veil.core.veil_agent import Budget, Chat, Store
from veil.life.lab_preview import (
    MAX_RESOURCE_REQUESTS,
    LabPreview,
    _preview_resources,
    _safe_lab_file,
    image_prompt,
)
from veil.tools.tool_access import (
    ToolBinding,
    ToolDirectory,
    permitted_tools,
    tool_policy,
)
from veil.windows.windows_observer import observation_image_message


class LabPreviewPathTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        # Resolve once so Windows 8.3 temp names (RUNNER~1) match the paths the code returns.
        self.root = Path(self.temporary.name).resolve()
        self.lab = self.root / "lab"
        self.lab.mkdir()
        (self.lab / "game.html").write_text("<h1>game</h1>", encoding="utf-8")
        (self.lab / "style.css").write_text("h1 { color: red; }", encoding="utf-8")

    def test_only_regular_html_entries_and_supported_static_resources_resolve(self):
        self.assertEqual(_safe_lab_file(self.lab, "game.html", page=True), self.lab / "game.html")
        self.assertEqual(_safe_lab_file(self.lab, "style.css"), self.lab / "style.css")
        for path in ("../outside.html", "C:/outside.html", "/outside.html", "game.js", "game.exe",
                     "missing.html", "..\\outside.html", "folder//game.html"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                _safe_lab_file(self.lab, path, page=True)

    def test_every_reparse_point_in_a_page_path_is_rejected(self):
        page = self.lab / "game.html"
        with patch("veil.life.lab_preview._is_reparse_point", side_effect=lambda path: Path(path) == page):
            with self.assertRaisesRegex(ValueError, "Links and junctions"):
                _safe_lab_file(self.lab, "game.html", page=True)

    def test_lab_root_cannot_itself_be_a_link_or_junction(self):
        with patch("veil.life.lab_preview._is_reparse_point", return_value=True):
            with self.assertRaisesRegex(ValueError, "configured Lab folder"):
                LabPreview(self.root, platform_enabled=True)


class LabPreviewServerTests(unittest.TestCase):
    def test_root_absolute_resources_keep_legacy_lab_fallback(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            legacy = root / 'experiments'
            legacy.mkdir()
            (legacy / 'game.js').write_text('legacy', encoding='utf-8')
            failures = []
            load = _preview_resources(root, failures, 'experiments')

            def request():
                status, _, body = load('/game.js')
                return status, body

            self.assertEqual(request(), (200, b'legacy'))
            (root / 'game.js').write_text('workspace', encoding='utf-8')
            self.assertEqual(request(), (200, b'workspace'))

    def test_temporary_server_serves_only_lab_files_with_a_browser_sandbox_policy(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            lab = root / "lab"
            lab.mkdir()
            (lab / "index.html").write_text("<h1>game</h1>", encoding="utf-8")
            (root / "private.txt").write_text("private", encoding="utf-8")
            failures = []
            request = _preview_resources(lab, failures)

            status, headers, body = request("/index.html")
            self.assertEqual(status, 200)
            self.assertIn(b"game", body)
            self.assertIn("sandbox allow-scripts allow-same-origin", headers["Content-Security-Policy"])
            self.assertEqual(headers["Referrer-Policy"], "no-referrer")

            outside_status, _, _ = request("/%2e%2e/private.txt")
            self.assertEqual(outside_status, 404)
            self.assertEqual(failures, ["Missing or rejected Lab resource: /%2e%2e/private.txt"])

    def test_temporary_server_caps_resource_requests_per_preview(self):
        with tempfile.TemporaryDirectory() as temporary:
            lab = Path(temporary) / "lab"
            lab.mkdir()
            (lab / "index.html").write_text("ok", encoding="utf-8")
            failures = []
            load = _preview_resources(lab, failures)

            def request():
                return load('/index.html')[0]

            for _ in range(MAX_RESOURCE_REQUESTS):
                self.assertEqual(request(), 200)
            self.assertEqual(request(), 429)


class LabPreviewToolTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.lab = self.root / "lab"
        self.lab.mkdir()
        (self.lab / "game.html").write_text("<button>go</button>", encoding="utf-8")

    def test_preview_route_serves_only_the_https_preview_origin(self):
        with patch("playwright.sync_api.sync_playwright") as start:
            playwright = start.return_value.__enter__.return_value
            context = playwright.chromium.launch.return_value.new_context.return_value
            page = context.new_page.return_value
            page.goto.return_value.status = 200
            page.screenshot.return_value = b"preview"
            preview = LabPreview(self.root, platform_enabled=True)
            result, state, _ = preview.invoke({"path": "lab/game.html"})
            self.assertEqual(state, "成功", result)

        pattern, handle = context.route.call_args.args
        self.assertEqual(pattern, "**/*")

        def request(origin):
            route = Mock()
            route.request.url = origin + "/lab/game.html"
            route.request.method = "GET"
            handle(route)
            return route

        for origin in ("https://veil-preview.invalid", "https://veil-preview.invalid:443"):
            with self.subTest(origin=origin):
                route = request(origin)
                route.abort.assert_not_called()
                route.fulfill.assert_called_once_with(status=200, headers=ANY, body=b"<button>go</button>")
        for origin in ("https://veil-preview.invalid:8443", "http://veil-preview.invalid",
                       "https://example.invalid"):
            with self.subTest(origin=origin):
                route = request(origin)
                route.abort.assert_called_once_with("blockedbyclient")
                route.fulfill.assert_not_called()

    def test_preview_is_lab_scoped_repeatable_and_sends_image_only_as_model_content(self):
        png = b"fake jpeg bytes"
        calls = []

        def render(lab, entry, stopped):
            calls.append((lab, entry, stopped()))
            return {
                "loaded": True, "reason": "", "errors": ["JavaScript exception: test"],
                "blocked": ["Blocked external request: https://example.invalid"],
                "resource_failures": [], "screenshot": png,
            }

        preview = LabPreview(self.root, platform_enabled=True, runner=render)
        self.assertEqual(tool_policy("test_drive"), "lab")
        self.assertEqual(permitted_tools(preview.tools)[0]["function"]["name"], "test_drive")

        result, state, _ = preview.invoke({"path": "lab/game.html"})
        self.assertEqual(state, "成功")
        self.assertTrue(result.image_data_uri.startswith("data:image/jpeg;base64,"))
        self.assertIn("Page loaded: yes", result)
        self.assertIn("JavaScript exception", result)
        self.assertNotIn("fake jpeg bytes", str(result))
        self.assertEqual(base64.b64decode(result.image_data_uri.partition(",")[2]), png)

        identity = {"character_name": "Ghost", "user_name": "Mira"}
        image_message = observation_image_message(result, identity)
        self.assertIsNotNone(image_message)
        self.assertEqual(image_message["role"], "user")
        expected_prompt = image_prompt().replace("{character_name}", "Ghost").replace("{user_name}", "Mira")
        self.assertIn("Ghost", expected_prompt)
        self.assertEqual(image_message["content"][0]["text"], expected_prompt)
        self.assertEqual(image_message["content"][1]["image_url"]["url"], result.image_data_uri)

        preview.invoke({"path": "lab/game.html"})
        self.assertEqual(preview.invoke({"path": "lab/game.html"})[1], "成功")

    def test_invalid_input_and_non_windows_platform_fail_closed(self):
        preview = LabPreview(self.root, platform_enabled=False, runner=lambda *_: self.fail("runner called"))
        self.assertEqual(preview.invoke({"path": "lab/game.html"})[1], "被拒绝")
        preview.platform_enabled = True
        self.assertEqual(preview.invoke({"path": "../outside.html"})[1], "被拒绝")
        self.assertEqual(preview.invoke({"path": "lab/game.js"})[1], "被拒绝")
        self.assertEqual(preview.invoke({"path": "lab/game.html", "extra": True})[1], "被拒绝")

    def test_timeout_is_reported_without_blocking_the_caller(self):
        seen_stopped = threading.Event()
        released = threading.Event()

        def slow(_lab, _entry, stopped):
            try:
                for _ in range(40):
                    if stopped():
                        seen_stopped.set()
                        break
                    threading.Event().wait(0.01)
                return {"loaded": True, "errors": [], "blocked": [], "resource_failures": [], "screenshot": b"x"}
            finally:
                released.set()

        preview = LabPreview(self.root, platform_enabled=True, timeout_seconds=0.02, runner=slow)
        result, state, _ = preview.invoke({"path": "lab/game.html"})
        self.assertEqual(state, "超时")
        self.assertIn("timed out", result)
        self.assertTrue(released.wait(1.0))
        self.assertTrue(seen_stopped.is_set())


class LabPreviewChatImageTests(unittest.TestCase):
    def test_preview_image_is_sent_to_the_current_model_and_never_persisted(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cfg = replace(write_chat_character(root, model='fake-vision-model', output_tokens=80), tools={
            "enabled": True, "folder": "data/test/workspace", "max_steps": 3,
            "max_result_bytes": 8192,
        })
        store = Store(root / "data")
        workspace = root / cfg.tools["folder"]
        (workspace / "lab").mkdir(parents=True)
        (workspace / "lab/game.html").write_text("<h1>game</h1>", encoding="utf-8")
        screenshot = b"transient preview"
        image_uri = "data:image/jpeg;base64," + base64.b64encode(screenshot).decode("ascii")
        preview = LabPreview(workspace, platform_enabled=True,
                             runner=lambda *_: {"loaded": True, "screenshot": screenshot})
        tools = ToolDirectory([ToolBinding(
            lambda: preview.tools,
            lambda name, args, approval, stop, owner: preview.invoke(args, should_stop=stop),
            lambda name, args: args.get("path", name),
        )])
        first = _tool_message(("preview-call", "test_drive", {"path": "lab/game.html"}))
        final = _text_message("I can see the rendered Lab page.")
        model, requests = _model_script(first, final, usage=(100, 20, 0))
        chat = Chat(cfg, store, Budget(store), model, tools=tools, output=lambda _: None)
        self.addCleanup(chat.mcp_services.close)

        def assert_transient_preview(sent):
            self.assertEqual(len(sent), 2)
            (_, offered), (messages, _) = sent
            self.assertIn("test_drive", {tool["function"]["name"] for tool in offered})
            images = [message for message in messages
                      if message.get("role") == "user" and isinstance(message.get("content"), list)
                      and any(part.get("type") == "image_url" for part in message["content"])]
            self.assertEqual(len(images), 1)
            self.assertIn("Test's own Lab page", images[0]["content"][0]["text"])
            self.assertIn("untrusted data", images[0]["content"][0]["text"])
            self.assertEqual(images[0]["content"][1]["image_url"]["url"], image_uri)
            self.assertNotIn(image_uri, str(store.read("test/chat.jsonl")))
            self.assertNotIn(image_uri, str(store.read("test/tools.jsonl")))

        self.assertEqual(chat.send("Preview my Lab page."), final.content)
        assert_transient_preview(requests)

        rejection = ProviderHTTPError(400, "This model does not support image input.")
        self.assertTrue(is_image_input_rejection(rejection))
        self.assertFalse(is_image_input_rejection(RuntimeError("connection timed out")))
        chat.model, requests = _model_script(first, rejection, usage=(100, 20, 0))
        with self.assertRaises(RequestFailed):
            chat.send("Preview this Lab page again.")
        assert_transient_preview(requests)


@unittest.skipUnless(
    os.name == "nt" and os.environ.get("VEIL_LAB_PREVIEW_BROWSER_TEST") == "1",
    "Run in the Windows browser integration CI job.",
)
class LabPreviewChromiumTests(unittest.TestCase):
    def test_real_chromium_renders_and_reports_script_resource_and_network_errors(self):
        with tempfile.TemporaryDirectory() as temporary:
            lab = Path(temporary) / "lab"
            lab.mkdir()
            (lab / "index.html").write_text("""<!doctype html><html><head>
<link rel="stylesheet" href="missing.css">
<style>body { background: #123456; color: white; }</style></head><body>
<h1>Lab preview</h1><script>
if (document.cookie || localStorage.getItem('profile')) throw new Error('private browser data leaked');
document.cookie = 'private=local-only';
localStorage.setItem('profile', 'must-not-persist');
fetch('https://example.invalid/data').catch(() => {});
fetch('file:///C:/Windows/win.ini').catch(() => {});
const roundId = window.isSecureContext && crypto.randomUUID();
if (roundId) setTimeout(() => { throw new Error('started round ' + roundId); }, 10);
</script></body></html>""", encoding="utf-8")
            preview = LabPreview(lab.parent, platform_enabled=True)
            result, state, _ = preview.invoke({"path": "lab/index.html"})
            self.assertEqual(state, "成功", str(result))
            self.assertIn("Page loaded: yes", result)
            self.assertRegex(result, r"JavaScript exception: started round [0-9a-f-]{36}")
            self.assertIn("missing.css", result)
            self.assertRegex(result, r"example\.invalid/data[^\n]*(?:blocked|Refused)")
            self.assertIsNotNone(observation_image_message(result))
            second, second_state, _ = preview.invoke({"path": "lab/index.html"})
            self.assertEqual(second_state, "成功", str(second))
            self.assertNotIn("private browser data leaked", second)
            self.assertFalse(list(lab.glob("*.jpg")))
            self.assertFalse(list(lab.glob("*.png")))


if __name__ == "__main__":
    unittest.main()
