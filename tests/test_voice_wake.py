import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from veil.server.voice_wake import (
    SPEAKER_MODEL,
    LocalVoice,
    keyword_tokens,
)


class VoiceWakeTests(unittest.TestCase):
    def test_character_name_keyword(self):
        with tempfile.TemporaryDirectory() as tmp:
            lexicon = Path(tmp) / "lexicon"
            lexicon.write_text("HEY HH EY1\nMIRA M IH1 R AH0\n", encoding="utf-8")
            self.assertEqual(keyword_tokens(lexicon, "Mira"), "HH EY1 M IH1 R AH0 @VEIL_WAKE\n")
            with self.assertRaises(ValueError):
                keyword_tokens(lexicon, "Unknown")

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
            manager = Mock()
            manager.verify.side_effect = [False, True]
            voice.manager = Mock(return_value=manager)
            with patch("veil.server.voice_wake.wav_bytes", return_value=b"wav") as encode, \
                    patch("veil.server.voice_wake.emit") as emitted:
                voice.listen()
            encode.assert_called_once_with("wake")
            self.assertEqual(manager.verify.call_count, 2)
            self.assertEqual([call.kwargs["data"] for call in emitted.call_args_list
                              if call.args == ("voice",)], ["d2F2"])


if __name__ == "__main__":
    unittest.main()
