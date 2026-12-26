"""Optional Windows voice entry. Audio stays local until keyword and speaker checks pass."""
from __future__ import annotations

import argparse
import io
import json
import math
import os
import re
import sys
import threading
import time
import wave
from pathlib import Path

from veil.paths import atomic_write_bytes

RATE = 16000
KWS_DIR = "sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20"
SPEAKER_MODEL = "3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx"
SPEAKER_THRESHOLD = 0.60
PROFILE_NAME = "voice-wake-profile.json"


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
        raise ValueError("The character name is not in the English wake-word lexicon.")
    return " ".join(found[word] for word in words) + " @VEIL_WAKE\n"


def command_text(text, name, *, after_wake=False):
    if not text:
        return None
    if not after_wake:
        match = re.match(r"^\s*(?:hey|嘿|嗨)[\s,，、:：]*" + re.escape(name)
                         + r"(?=$|[^a-zA-Z])", text, re.IGNORECASE)
        if not match:
            return None
        text = text[match.end():]
    text = text.strip(" \t\r\n,，。.!！?？:：、")
    if text.startswith("/"):
        return None
    return text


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
        self.vad_config.silero_vad.min_silence_duration = 0.55
        self.vad_config.silero_vad.max_speech_duration = 15.0
        self.vad_config.num_threads = 1
        self.vad_config.sample_rate = RATE
        self.window_size = self.vad_config.silero_vad.window_size

    def load_keyword(self):
        folder = self.models / KWS_DIR
        prefix = "epoch-13-avg-2-chunk-16-left-64"
        keyword_file = self.models / "keywords.txt"
        atomic_write_bytes(keyword_file, keyword_tokens(folder / "en.phone", self.name).encode())
        self.kws = self.sherpa.KeywordSpotter(
            tokens=str(folder / "tokens.txt"),
            encoder=str(folder / f"encoder-{prefix}.int8.onnx"),
            decoder=str(folder / f"decoder-{prefix}.onnx"),
            joiner=str(folder / f"joiner-{prefix}.int8.onnx"),
            keywords_file=str(keyword_file), num_threads=1, provider="cpu")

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
        if not vectors or not all(len(v) == dim and all(math.isfinite(x) for x in v)
                                  for v in vectors) or not manager.add("owner", vectors):
            raise ValueError("Invalid local voice enrollment. Record it again.")
        return manager

    def segments(self, deadline=None):
        import sounddevice as sd
        vad = self.sherpa.VoiceActivityDetector(self.vad_config, buffer_size_in_seconds=20)
        with sd.InputStream(samplerate=RATE, channels=1, dtype="float32",
                            blocksize=self.window_size) as mic:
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
        raise ValueError("声纹录入超时，原声纹未修改。")

    def listen(self, config_root):
        from veil.chat.voice_output import transcribe_voice
        saved = json.loads(self.profile.read_text(encoding="utf-8"))
        if saved.get("model") != SPEAKER_MODEL or len(saved.get("vectors", [])) != 3:
            raise ValueError("请先录入声纹。")
        self.load_keyword()
        armed_until = 0.0
        emit("status", text=f"监听中 · Hey {self.name}")
        for samples in self.segments():
            after_wake = time.monotonic() < armed_until
            armed_until = 0.0
            if not after_wake and not self.keyword(samples):
                continue
            vector = self.embedding(samples)
            matches = vector is not None and self.manager(saved["vectors"]).verify("owner", vector, SPEAKER_THRESHOLD)
            self.extractor = None  # Keep the larger speaker model out of the idle listener.
            if not matches:
                continue
            emit("status", text="已核验声音 · 正在识别")
            text, error = transcribe_voice(config_root, wav_bytes(samples), "audio/wav", "wake.wav")
            if error:
                emit("status", text="语音识别失败，请重说唤醒词。")
                continue
            command = command_text(text, self.name, after_wake=after_wake)
            if command == "" and not after_wake:
                armed_until = time.monotonic() + 6
                emit("status", text="已唤醒，继续说话。")
            elif command:
                emit("command", text=command)
            if not armed_until:
                emit("status", text=f"监听中 · Hey {self.name}")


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
    if args.parent_pipe:
        def parent_closed():
            sys.stdin.buffer.read()
            os._exit(0)
        threading.Thread(target=parent_closed, daemon=True).start()
    try:
        engine = LocalVoice(args.root / ".deps" / "voice-models", args.profile, args.name)
        if args.mode == "enroll":
            engine.enroll()
        else:
            engine.listen(args.root)
        return 0
    except Exception as error:
        emit("error", text=f"语音唤醒未启动或已停止：{type(error).__name__}。请检查录入、音频设备和模型安装。")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
