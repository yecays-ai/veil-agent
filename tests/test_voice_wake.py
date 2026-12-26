import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from veil.server.voice_wake import (
    SPEAKER_MODEL,
    LocalVoice,
    command_text,
    keyword_tokens,
)


class VoiceWakeTests(unittest.TestCase):
    def test_character_name_and_prefix(self):
        self.assertEqual(command_text("Hey Mira, play music", "Mira"), "play music")
        self.assertEqual(command_text("Hey Mira!", "Mira"), "")
        self.assertIsNone(command_text("I was talking about Hey Mira", "Mira"))
        self.assertIsNone(command_text("Hey Mira /quit", "Mira"))
        self.assertEqual(command_text("放首歌", "Mira", after_wake=True), "放首歌")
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
            voice.segments = lambda: iter(["ambient", "other speaker", "wake", "command", "unarmed"])
            voice.keyword = Mock(side_effect=[False, True, True, False])
            voice.embedding = Mock(return_value=[1])
            manager = Mock()
            manager.verify.side_effect = [False, True, True]
            voice.manager = Mock(return_value=manager)
            with patch("veil.chat.voice_output.transcribe_voice", side_effect=[
                ("Hey Mira", None), ("放首歌", None),
            ]) as stt, patch("veil.server.voice_wake.wav_bytes", return_value=b"wav"), \
                    patch("veil.server.voice_wake.emit") as emitted:
                voice.listen(Path(tmp))
            self.assertEqual(stt.call_count, 2)
            self.assertEqual(manager.verify.call_count, 3)
            self.assertEqual([call.kwargs["text"] for call in emitted.call_args_list
                              if call.args == ("command",)], ["放首歌"])


if __name__ == "__main__":
    unittest.main()
