"""Pinned public model artifacts; runtime does not download weights."""
import hashlib
import json
from pathlib import Path

MODEL_ID = "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17"
ARCHIVE_URL = "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/" + MODEL_ID + ".tar.bz2"
ARCHIVE_SHA256 = "7d1efa2138a65b0b488df37f8b89e3d91a60676e416f515b952358d83dfd347e"
ARCHIVE_BYTES = 163002883
ARTIFACTS = {
    "model.int8.onnx": (239233841, "c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51"),
    "tokens.txt": (315894, "f449eb28dc567533d7fa59be34e2abca8784f771850c78a47fb731a31429a1dc"),
    "test_wavs/en.wav": (228908, "eb1eb008904465b74c304aad8342e8c7d3c6e61ffe9f66adcaca9cf0f76a93f4"),
    "test_wavs/zh.wav": (178988, "b77f1794fe374a0ba1ee1dc458bfaf9349496cbbfc32780c50ba3c5a7ad8e373"),
}


def file_sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def validate_model(directory):
    directory = Path(directory)
    if directory.is_symlink() or not directory.is_dir():
        return False
    for name in ("model.int8.onnx", "tokens.txt"):
        path = directory / name
        size, checksum = ARTIFACTS[name]
        if path.is_symlink() or not path.is_file() or path.stat().st_size != size:
            return False
        if file_sha256(path) != checksum:
            return False
    return True


def manifest():
    return {
        "model_id": MODEL_ID, "source": ARCHIVE_URL, "archive_sha256": ARCHIVE_SHA256,
        "files": {name: {"size": size, "sha256": checksum} for name, (size, checksum) in ARTIFACTS.items()},
    }


def write_manifest(directory):
    path = Path(directory) / "manifest.json"
    path.write_text(json.dumps(manifest(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    path.chmod(0o600)
