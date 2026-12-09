import json
from unittest.mock import Mock, patch

from veil.server.chat_translation import translate_bubble


def test_translation_requires_explicit_configuration(tmp_path):
    with patch("veil.server.chat_translation.http.client.HTTPSConnection") as connect:
        assert translate_bubble("Good night, love.", tmp_path)[0] == 503
        assert translate_bubble("晚安，Peter", tmp_path) == (200, {"translation": ""})
        assert translate_bubble("Open https://example.net", tmp_path) == (200, {"translation": ""})
        connect.assert_not_called()


def test_translation_sends_only_the_bubble_and_caches_success(tmp_path):
    (tmp_path / ".env").write_text("VEIL_TRANSLATION_SILICONFLOW_KEY=fake-translation-key\n")
    response = Mock(status=200)
    response.read.return_value = json.dumps({
        "choices": [{"message": {"content": "晚安，亲爱的。"}, "finish_reason": "stop"}],
    }).encode()
    with patch("veil.server.chat_translation.http.client.HTTPSConnection") as connect:
        conn = connect.return_value
        conn.getresponse.return_value = response
        result = (200, {"translation": "晚安，亲爱的。"})
        assert translate_bubble("Good night, darling.", tmp_path) == result
        assert translate_bubble("Good night, darling.", tmp_path) == result
        method, path, payload, _ = conn.request.call_args.args
        assert (method, path) == ("POST", "/v1/chat/completions")
        data = json.loads(payload)
        assert data["model"] == "tencent/Hunyuan-MT-7B"
        assert len(data["messages"]) == 1
        assert data["messages"][0]["content"].endswith("\n\nGood night, darling.")
        connect.assert_called_once_with("api.siliconflow.cn", timeout=7)
        conn.close.assert_called_once()


def test_provider_limit_does_not_return_or_cache_partial_translation(tmp_path):
    (tmp_path / ".env").write_text("VEIL_TRANSLATION_SILICONFLOW_KEY=fake-translation-key\n")
    with patch("veil.server.chat_translation.http.client.HTTPSConnection") as connect:
        conn = connect.return_value
        conn.getresponse.return_value = Mock(status=429)
        for _ in range(2):
            assert translate_bubble("Please try next week.", tmp_path)[0] == 502
        assert conn.request.call_count == 2
