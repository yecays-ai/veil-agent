"""Install the optional local Windows voice models in a separate environment."""
import shutil
import subprocess
import sys
import tarfile
import tempfile
import venv
from hashlib import sha256
from pathlib import Path
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
ENV = ROOT / ".deps" / "voice-wake"
MODELS = ROOT / ".deps" / "voice-models"
RELEASE = "https://github.com/k2-fsa/sherpa-onnx/releases/download/"
ASSETS = (
    ("kws-models", "sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20.tar.bz2",
     "68447f4fbc67e70eee3a93961f36e81e98f47aeF73ce7e7ca00885c6cd3616a6"),
    ("speaker-recongition-models", "3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx",
     "e6af4d4c444f3dab01d991bb9b7d5af98eb979e329f6c8880a19d5553561ed25"),
    ("asr-models", "silero_vad.onnx",
     "9e2449e1087496d8d4caba907f23e0bd3f78d91fa552479bb9c23ac09cbb1fd6"),
)


def main():
    if sys.platform != "win32":
        raise SystemExit("This first voice-wake integration uses Windows.")
    if not hasattr(tarfile, "data_filter"):
        raise SystemExit("请升级到提供 tarfile 安全解压过滤器的 Python 3.11 补丁版本或 3.12+。")
    venv.EnvBuilder(with_pip=True).create(ENV)
    subprocess.run([str(ENV / "Scripts" / "python.exe"), "-m", "pip", "install",
                    "sherpa-onnx==2.0.4", "sounddevice==0.5.6", "numpy==2.5.5",
                    "cffi==2.1.1", "pycparser==3.12"], check=True)
    MODELS.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=MODELS) as temporary:
        for tag, name, digest in ASSETS:
            destination = Path(temporary) / name
            print(f"Downloading {name}", flush=True)
            with urlopen(f"{RELEASE}{tag}/{name}", timeout=60) as response, destination.open("wb") as target:
                shutil.copyfileobj(response, target)
            if sha256(destination.read_bytes()).hexdigest() != digest.lower():
                raise ValueError(f"Checksum mismatch: {name}")
            if name.endswith(".tar.bz2"):
                with tarfile.open(destination) as archive:
                    archive.extractall(MODELS, filter="data")
            else:
                destination.replace(MODELS / name)
    print("Voice wake installed. Use the VEIL tray menu to enroll and start.")


if __name__ == "__main__":
    main()
