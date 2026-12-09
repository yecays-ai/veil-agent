import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

from veil.core.budget import Budget
from veil.server.chat_translation import _has_zero_price, eligible, translate_bubble
from veil.system.ledger_recovery import Store


def _translator(tmp_path):
    budget = Budget(Store(tmp_path / "data"))
    return budget, lambda text: translate_bubble(text, tmp_path, budget, "lab")


def test_translation_requires_explicit_configuration(tmp_path):
    _, translate = _translator(tmp_path)
    with patch("veil.server.chat_translation._price_allows_translation", return_value=True), \
         patch("veil.server.chat_translation.http.client.HTTPSConnection") as connect:
        assert translate("Good night, love.")[0] == 503
        assert translate("晚安。") == (200, {"translation": ""})
        assert translate("Open https://example.net") == (200, {"translation": ""})
        connect.assert_not_called()


def test_translation_sends_only_the_bubble_and_caches_success(tmp_path):
    budget, translate = _translator(tmp_path)
    (tmp_path / ".env").write_text("VEIL_TRANSLATION_SILICONFLOW_KEY=fake-translation-key\n")
    response = Mock(status=200)
    response.read.return_value = json.dumps({
        "choices": [{"message": {"content": "这张画午饭前需要一份草稿。"}, "finish_reason": "stop"}],
    }).encode()
    with patch("veil.server.chat_translation._price_allows_translation", return_value=True), \
         patch("veil.server.chat_translation.http.client.HTTPSConnection") as connect:
        conn = connect.return_value
        conn.getresponse.return_value = response
        result = (200, {"translation": "这张画午饭前需要一份草稿。"})
        original = "The sketch needs a 草稿. Open `go-ios` before lunch."
        assert translate(original) == result
        assert translate(original) == result
        method, path, payload, _ = conn.request.call_args.args
        assert (method, path) == ("POST", "/v1/chat/completions")
        data = json.loads(payload)
        assert data["model"] == "tencent/Hunyuan-MT-7B"
        assert len(data["messages"]) == 1
        assert "Keep existing Simplified Chinese words and names" in data["messages"][0]["content"]
        assert "Keep inline code and tool names unchanged" in data["messages"][0]["content"]
        assert data["messages"][0]["content"].endswith("\n\n" + original)
        connect.assert_called_once_with("api.siliconflow.cn", timeout=7)
        conn.close.assert_called_once()
        ledger = budget.store.read_incremental("costs.jsonl")
        assert [row["type"] for row in ledger] == ["reserve", "dispatch", "settle"]
        assert ledger[0]["amount"] == ledger[2]["amount"] == "0"
        assert ledger[0]["accounting"] == "bubble-translation"


def test_provider_limit_does_not_return_or_cache_partial_translation(tmp_path):
    _, translate = _translator(tmp_path)
    (tmp_path / ".env").write_text("VEIL_TRANSLATION_SILICONFLOW_KEY=fake-translation-key\n")
    with patch("veil.server.chat_translation._price_allows_translation", return_value=True), \
         patch("veil.server.chat_translation.http.client.HTTPSConnection") as connect:
        conn = connect.return_value
        conn.getresponse.return_value = Mock(status=429)
        for _ in range(2):
            assert translate("Please try next week.")[0] == 502
        assert conn.request.call_count == 2


def test_hourly_limit_blocks_uncached_upstream_calls(tmp_path):
    from collections import deque

    _, translate = _translator(tmp_path)

    (tmp_path / ".env").write_text("VEIL_TRANSLATION_SILICONFLOW_KEY=fake-hourly-key\n")
    with patch("veil.server.chat_translation._CALLS", deque([10])), \
         patch("veil.server.chat_translation._HOURLY_LIMIT", 1), \
         patch("veil.server.chat_translation.monotonic", return_value=11), \
         patch("veil.server.chat_translation.http.client.HTTPSConnection") as connect:
        status, data = translate("Do not start another upstream call.")
        assert (status, data["code"]) == (429, "translation_limit")
        connect.assert_not_called()


def _price_page(input_price, output_price):
    obj = {
        "pricing": [
            {"specification": "prompt", "unitOfGood": "/ M Tokens", "price": input_price},
            {"specification": "completion", "unitOfGood": "/ M Tokens", "price": output_price},
        ],
        "subType": "chat", "currency": "CNY", "modelInfo": [],
        "modelName": "tencent/Hunyuan-MT-7B",
    }
    # Match the embedded JSON string served by the public website, without copying the page.
    return json.dumps(json.dumps(obj, separators=(",", ":")))


def test_official_price_row_requires_both_exact_zero_rates():
    page = _price_page("0", "0")
    assert _has_zero_price(page)
    assert not _has_zero_price(_price_page("1", "0"))
    assert not _has_zero_price(_price_page("0", "1"))
    assert not _has_zero_price(page.replace("tencent/", "another/"))
    assert not _has_zero_price(page + page)


def test_unverified_price_blocks_before_sending(tmp_path):
    budget, translate = _translator(tmp_path)
    (tmp_path / ".env").write_text("VEIL_TRANSLATION_SILICONFLOW_KEY=fake-price-key\n")
    with patch("veil.server.chat_translation._price_allows_translation", return_value=False), \
         patch("veil.server.chat_translation.http.client.HTTPSConnection") as connect:
        status, data = translate("If the price is unverified, do not translate.")
        assert (status, data["code"]) == (429, "translation_budget_blocked")
        connect.assert_not_called()
        assert budget.store.read_incremental("costs.jsonl") == []


def test_shared_spend_limit_blocks_before_sending(tmp_path):
    budget, translate = _translator(tmp_path)
    (tmp_path / ".env").write_text("VEIL_TRANSLATION_SILICONFLOW_KEY=fake-limited-key\n")
    reservation = budget.reserve_amount("lab", "ordinary-model", 2, "test-spend")
    budget.settle_estimate(reservation)
    budget.daily = 1
    with patch("veil.server.chat_translation._price_allows_translation", return_value=True), \
         patch("veil.server.chat_translation.http.client.HTTPSConnection") as connect:
        status, data = translate("If the shared budget is exceeded, do not translate.")
        assert (status, data["code"]) == (429, "translation_budget_blocked")
        connect.assert_not_called()

class MixedBubbleEligibilityTests(TestCase):
    def test_mixed_sentence_does_not_skip_and_non_translation_cases_stay_out(self):
        self.assertTrue(eligible("Ready for 午饭 yet?"))
        self.assertTrue(eligible("只要 it works 就行"))
        self.assertTrue(eligible("等我一下，okay"))
        self.assertTrue(eligible("Ready for lunch?"))
        self.assertTrue(eligible("Try `go-ios` again later."))
        for text in ("已经好了", "打开 https://example.invalid when ready", "用 `echo hello` 看看",
                     "`go-ios`", "Run this:\n```\nprintln()\n```", "Open `go-ios first"):
            with self.subTest(text=text):
                self.assertFalse(eligible(text))


class ParallelBubbleTranslationTests(TestCase):
    def test_different_bubble_requests_overlap_without_retranslating_duplicates(self):
        from concurrent.futures import Future, ThreadPoolExecutor
        from tempfile import TemporaryDirectory
        from threading import Event

        slow_started, release_slow = Event(), Event()
        fast_finished, duplicate_waiting = Event(), Event()
        requests = []

        def fake_translate(text, *_):
            requests.append(text)
            if text.startswith("Slow"):
                slow_started.set()
                if not release_slow.wait(6):
                    raise AssertionError("test did not release slow translation")
                return "慢的一句"
            fast_finished.set()
            return "快的一句"

        class ObservedFuture(Future):
            def result(self, timeout=None):
                duplicate_waiting.set()
                return super().result(timeout=timeout)

        with TemporaryDirectory() as temp:
            root = Path(temp)
            (root / ".env").write_text("VEIL_TRANSLATION_SILICONFLOW_KEY=synthetic\n")
            _, translate = _translator(root)
            with patch("veil.server.chat_translation._translate", side_effect=fake_translate), \
                 patch("veil.server.chat_translation.Future", ObservedFuture), \
                 ThreadPoolExecutor(max_workers=3) as executor:
                slow = executor.submit(translate, "Slow original")
                try:
                    self.assertTrue(slow_started.wait(3))
                    duplicate = executor.submit(translate, "Slow original")
                    self.assertTrue(duplicate_waiting.wait(3))
                    fast = executor.submit(translate, "Fast original")
                    self.assertTrue(fast_finished.wait(3))
                    self.assertEqual(fast.result(timeout=1), (200, {"translation": "快的一句"}))
                    self.assertFalse(slow.done())
                finally:
                    release_slow.set()
                self.assertEqual(slow.result(timeout=3), duplicate.result(timeout=3))
            self.assertEqual(requests, ["Slow original", "Fast original"])
