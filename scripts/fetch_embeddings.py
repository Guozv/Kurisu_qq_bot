"""Install the pinned local CPU encoder. Run explicitly during deployment, never from chat."""
from __future__ import annotations

import argparse
import hashlib
import os
import shutil
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.request import urlopen

REVISION = "75c43b069aac4d136ba6bc1122f995fedcfd2781"
REPO = "Xenova/bge-small-zh-v1.5"
FILES = {
    "onnx/model_int8.onnx": "b9837c19ce154ff0726d398ee77abbc03a7faf0476c6f93016c84e531be7ebb5",
    "tokenizer.json": "48cea5d44424912a6fd1ea647bf4fe50b55ab8b1e5879c3275f80e339e8fae26",
}


def vector_dir() -> Path:
    return Path(os.environ.get("KURISU_VECTOR_DIR") or "data/models/bge-small-zh-v1.5")


def verified(path: Path, expected: str) -> bool:
    if not path.is_file():
        return False
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() == expected


def install(directory: Path, *, check=False):
    for remote, digest in FILES.items():
        path = directory / Path(remote).name
        if verified(path, digest):
            continue
        if check:
            raise ValueError(f"Missing file or SHA-256 mismatch: {path}")
        directory.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=directory, delete_on_close=False) as temp:
            url = f"https://huggingface.co/{REPO}/resolve/{REVISION}/{remote}"
            with urlopen(url, timeout=120) as response:
                shutil.copyfileobj(response, temp)
            temp.close()
            if not verified(Path(temp.name), digest):
                raise ValueError(f"SHA-256 mismatch: {remote}")
            os.replace(temp.name, path)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dir", type=Path, default=vector_dir())
    parser.add_argument("--check", action="store_true", help="Verify files locally without downloading")
    args = parser.parse_args()
    install(args.dir, check=args.check)
    print(f"{REPO}@{REVISION} verified in {args.dir}")
