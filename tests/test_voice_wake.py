import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from veil.server.voice_wake import (
    SPEAKER_MODEL,
    LocalVoice,
    VoiceWakeError,
    keyword_tokens,
    main,
)


class VoiceWakeTests(unittest.TestCase):
    def test_character_name_keyword(self):
        with tempfile.TemporaryDirectory() as tmp:
            lexicon = Path(tmp) / "lexicon"
            lexicon.write_text("HEY HH EY1\nMIRA M IH1 R AH0\n", encoding="utf-8")
            self.assertEqual(keyword_tokens(lexicon, "Mira"), "HH EY1 M IH1 R AH0 @VEIL_WAKE\n")
            with self.assertRaises(ValueError):
                keyword_tokens(lexicon, "Unknown")

    def test_safe_errors_are_actionable_but_other_errors_are_not_exposed(self):
        args = ["voice_wake", "listen", "--name", "Mira", "--root", ".", "--profile", "test"]
        for error, expected in (
            (VoiceWakeError("请重新录入"), "请重新录入"),
            (RuntimeError("private-path"), None),
        ):
            with self.subTest(error=type(error).__name__), patch("sys.argv", args), \
                    patch("veil.server.voice_wake.import_module"), \
                    patch("veil.server.voice_wake.LocalVoice", side_effect=error), \
                    patch("veil.server.voice_wake.emit") as emitted:
                self.assertEqual(main(), 1)
                text = emitted.call_args.kwargs["text"]
                if expected:
                    self.assertEqual(text, expected)
                else:
                    self.assertIn("RuntimeError", text)
                    self.assertNotIn("private-path", text)

    def test_local_gate_and_single_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "profile.json"
            profile.write_text(json.dumps({"model": SPEAKER_MODEL, "vectors": [[1], [1], [1]]}))
            voice = LocalVoice.__new__(LocalVoice)
            voice.name, voice.profile = "Mira", profile
            voice.load_keyword = Mock()
            voice.segments = lambda: iter(["ambient", "other speaker", "wake", "unarmed"])
            voice.keyword = Mock(side_effect=[False, True, True, False])
            voice.embedding = Mock(return_value=[1])
            voice.feedback = Mock()
            manager = Mock()
            manager.verify.side_effect = [False, True]
            voice.manager = Mock(return_value=manager)
            with patch("veil.server.voice_wake.wav_bytes", return_value=b"wav") as encode, \
                    patch("veil.server.voice_wake.emit") as emitted:
                voice.listen()
            encode.assert_called_once_with("wake")
            self.assertEqual(manager.verify.call_count, 2)
            self.assertEqual([call.args for call in voice.feedback.call_args_list], [(False,), (True,)])
            statuses = [call.kwargs["text"] for call in emitted.call_args_list if call.args == ("status",)]
            self.assertTrue(any("未识别唤醒词" in text for text in statuses))
            self.assertTrue(any("声纹未通过" in text for text in statuses))
            self.assertEqual([call.kwargs["data"] for call in emitted.call_args_list
                              if call.args == ("voice",)], ["d2F2"])


if __name__ == "__main__":
    unittest.main()
