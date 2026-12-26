"""Optional Windows voice entry. Audio stays local until keyword and speaker checks pass."""
from __future__ import annotations

import argparse
import base64
import io
import json
import math
import os
import sys
import tempfile
import threading
import time
import wave
from importlib import import_module
from pathlib import Path

from veil.paths import atomic_write_bytes

RATE = 16000
KWS_DIR = "sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20"
SPEAKER_MODEL = "3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx"
SPEAKER_THRESHOLD = 0.60


class VoiceWakeError(ValueError):
    """A safe, actionable message for the user."""


def emit(kind, **fields):
    print(json.dumps({"kind": kind, **fields}, ensure_ascii=False), flush=True)


def keyword_tokens(lexicon, name):
    words = ("HEY " + name.upper()).split()
    wanted = set(words)
    found = {}
    for line in lexicon.read_text(encoding="utf-8").splitlines():
        word, _, phones = line.partition(" ")
        if word in wanted and word not in found:
            found[word] = phones.strip()
    if not all(found.get(word) for word in words):
        raise VoiceWakeError("角色名不在英文唤醒词词典中，请使用受支持的英文名。")
    return " ".join(found[word] for word in words) + " @VEIL_WAKE\n"


def wav_bytes(samples):
    import numpy as np
    output = io.BytesIO()
    with wave.open(output, "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(RATE)
        f.writeframes((np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes())
    return output.getvalue()


class LocalVoice:
    def __init__(self, models, profile, name):
        import sherpa_onnx as sherpa
        self.sherpa = sherpa
        self.profile = profile
        self.name = name
        self.models = models
        self.extractor = None
        self.vad_config = sherpa.VadModelConfig()
        self.vad_config.silero_vad.model = str(models / "silero_vad.onnx")
        self.vad_config.silero_vad.min_silence_duration = 0.85
        self.vad_config.silero_vad.max_speech_duration = 15.0
        self.vad_config.num_threads = 1
        self.vad_config.sample_rate = RATE
        self.window_size = self.vad_config.silero_vad.window_size

    def load_keyword(self):
        folder = self.models / KWS_DIR
        prefix = "epoch-13-avg-2-chunk-16-left-64"
        with tempfile.TemporaryDirectory(dir=self.profile.parent) as temporary:
            keyword_file = Path(temporary) / "keywords.txt"
            atomic_write_bytes(keyword_file, keyword_tokens(folder / "en.phone", self.name).encode())
            self.kws = self.sherpa.KeywordSpotter(
                tokens=str(folder / "tokens.txt"),
                encoder=str(folder / f"encoder-{prefix}.int8.onnx"),
                decoder=str(folder / f"decoder-{prefix}.onnx"),
                joiner=str(folder / f"joiner-{prefix}.int8.onnx"),
                keywords_file=str(keyword_file), num_threads=1, max_active_paths=8, provider="cpu")

    def speaker(self):
        if self.extractor is None:
            self.extractor = self.sherpa.SpeakerEmbeddingExtractor(
                self.sherpa.SpeakerEmbeddingExtractorConfig(
                    model=str(self.models / SPEAKER_MODEL), num_threads=1, provider="cpu"))
        return self.extractor

    def embedding(self, samples):
        if len(samples) < RATE:
            return None
        stream = self.speaker().create_stream()
        stream.accept_waveform(RATE, samples)
        stream.input_finished()
        if not self.extractor.is_ready(stream):
            return None
        vector = list(self.extractor.compute(stream))
        return vector if all(math.isfinite(v) for v in vector) else None

    def keyword(self, samples):
        import numpy as np
        stream = self.kws.create_stream()
        # Only search the beginning of an utterance, not incidental mentions later.
        stream.accept_waveform(RATE, samples[:int(2.5 * RATE)])
        stream.accept_waveform(RATE, np.zeros(RATE // 2, dtype=np.float32))
        stream.input_finished()
        while self.kws.is_ready(stream):
            self.kws.decode_stream(stream)
            # The Python convenience getter consumes the result; read the native result once.
            result = self.kws.keyword_spotter.get_result(stream)
            if result.keyword:
                return bool(result.timestamps and result.timestamps[0] <= 1.2)
        return False

    def manager(self, vectors):
        dim = self.speaker().dim
        manager = self.sherpa.SpeakerEmbeddingManager(dim)
        if not vectors or not all(isinstance(v, list) and len(v) == dim
                                  and all(isinstance(x, (int, float)) and math.isfinite(x) for x in v)
                                  for v in vectors) or not manager.add("owner", vectors):
            raise VoiceWakeError("本机声纹无效，请重新录入。")
        return manager

    def segments(self, deadline=None):
        import sounddevice as sd
        vad = self.sherpa.VoiceActivityDetector(self.vad_config, buffer_size_in_seconds=20)
        with sd.InputStream(samplerate=RATE, channels=1, dtype="float32",
                            blocksize=self.window_size) as mic:
            if deadline is None:
                emit("status", text=f"监听中 · Hey {self.name}")
            while deadline is None or time.monotonic() < deadline:
                samples, overflow = mic.read(self.window_size)
                if overflow:
                    vad.reset()
                    continue
                vad.accept_waveform(samples[:, 0])
                while not vad.empty():
                    segment = vad.front.samples.copy()
                    vad.pop()
                    yield segment

    def enroll(self):
        vectors = []
        emit("status", text="录入声纹 0/3：请说三句约 3–5 秒的自然语句，句间停顿。")
        for samples in self.segments(time.monotonic() + 60):
            if len(samples) < 2 * RATE or not (vector := self.embedding(samples)):
                continue
            if vectors and not self.manager(vectors).verify("owner", vector, SPEAKER_THRESHOLD):
                emit("status", text="声音不一致，请本人再说一句。")
                continue
            vectors.append(vector)
            emit("status", text=f"录入声纹 {len(vectors)}/3")
            if len(vectors) == 3:
                atomic_write_bytes(self.profile, json.dumps({
                    "model": SPEAKER_MODEL, "vectors": vectors,
                }, allow_nan=False).encode())
                emit("enrolled")
                return
        raise VoiceWakeError("声纹录入超时，原声纹未修改。")

    def listen(self):
        try:
            saved = json.loads(self.profile.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise VoiceWakeError("无法读取本机声纹，请先录入声纹。") from error
        vectors = saved.get("vectors") if isinstance(saved, dict) else None
        if not isinstance(vectors, list) or len(vectors) != 3 or saved.get("model") != SPEAKER_MODEL:
            raise VoiceWakeError("本机声纹无效，请重新录入。")
        self.load_keyword()
        for samples in self.segments():
            if not self.keyword(samples):
                emit("status", text=f"监听中 · Hey {self.name}（最近未识别唤醒词）")
                continue
            vector = self.embedding(samples)
            matches = vector is not None and self.manager(vectors).verify("owner", vector, SPEAKER_THRESHOLD)
            self.extractor = None  # Keep the larger speaker model out of the idle listener.
            if matches:
                emit("voice", data=base64.b64encode(wav_bytes(samples)).decode("ascii"),
                     duration=len(samples) / RATE)
                self.feedback(True)
            else:
                emit("status", text=f"监听中 · Hey {self.name}（声纹未通过）")
                self.feedback(False)

    @staticmethod
    def feedback(accepted):
        import winsound
        try:
            winsound.MessageBeep(winsound.MB_OK if accepted else winsound.MB_ICONEXCLAMATION)
        except RuntimeError:
            pass  # System sound unavailable; the tray still reports the result.


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("enroll", "listen"))
    parser.add_argument("--name", required=True)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--profile", type=Path, required=True)
    parser.add_argument("--parent-pipe", action="store_true")
    args = parser.parse_args()
    # NumPy/OpenBLAS otherwise reserves a large thread pool even for this mono stream.
    os.environ.update(OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1", MKL_NUM_THREADS="1")
    try:
        # Load native audio dependencies before the pipe watcher starts.
        # On Windows, importing NumPy after the watcher begins can deadlock.
        import_module("numpy")
        import_module("sounddevice")
        if args.parent_pipe:
            def parent_closed():
                sys.stdin.buffer.read()
                os._exit(0)
            threading.Thread(target=parent_closed, daemon=True).start()
        engine = LocalVoice(args.root / ".deps" / "voice-models", args.profile, args.name)
        if args.mode == "enroll":
            engine.enroll()
        else:
            engine.listen()
        return 0
    except VoiceWakeError as error:
        emit("error", text=str(error))
        return 1
    except Exception as error:
        emit("error", text=f"语音唤醒未启动或已停止：{type(error).__name__}。请检查录入、音频设备和模型安装。")
        return 1


if __name__ == "__main__":
    result = main()
    if "--parent-pipe" in sys.argv:
        os._exit(result)  # Do not finalize Python with the pipe reader blocked.
    raise SystemExit(result)
