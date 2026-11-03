"""Download fixed public SenseVoice assets and publish only verified files."""
import argparse
import fcntl
import os
import shutil
import tarfile
import tempfile
import urllib.request
from pathlib import Path, PurePosixPath

from services.speech_recognizer.model import (
    ARCHIVE_BYTES,
    ARCHIVE_SHA256,
    ARCHIVE_URL,
    ARTIFACTS,
    MODEL_ID,
    file_sha256,
    validate_model,
    write_manifest,
)


class ModelPreparationError(RuntimeError):
    pass


def download_archive(path):
    request = urllib.request.Request(ARCHIVE_URL, headers={"User-Agent": "Kurisu-QQ-Speech-Model/1"})
    total = 0
    with urllib.request.urlopen(request, timeout=60) as response, Path(path).open("xb") as target:
        while chunk := response.read(1024 * 1024):
            total += len(chunk)
            if total > ARCHIVE_BYTES:
                raise ModelPreparationError("Model archive exceeds the pinned size")
            target.write(chunk)
    if total != ARCHIVE_BYTES or file_sha256(path) != ARCHIVE_SHA256:
        raise ModelPreparationError("Model archive checksum mismatch")


def extract_verified(archive, destination):
    """Never pass archive-controlled paths to extract/extractall."""
    destination = Path(destination)
    found = set()
    expanded = count = 0
    with tarfile.open(archive, "r|bz2") as stream:
        for member in stream:
            count += 1
            path = PurePosixPath(member.name)
            if (count > 1000 or path.is_absolute() or ".." in path.parts
                    or member.issym() or member.islnk() or not (member.isfile() or member.isdir())):
                raise ModelPreparationError("Unsafe model archive")
            expanded += member.size
            if expanded > 512 * 1024 * 1024:
                raise ModelPreparationError("Model archive expansion exceeds limit")
            if not path.parts or path.parts[0] != MODEL_ID:
                raise ModelPreparationError("Unexpected model archive root")
            relative = str(PurePosixPath(*path.parts[1:]))
            if member.isdir() or relative not in ARTIFACTS:
                continue
            if relative in found or member.size != ARTIFACTS[relative][0]:
                raise ModelPreparationError("Unexpected or duplicate model artifact")
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            source = stream.extractfile(member)
            if source is None:
                raise ModelPreparationError("Missing model artifact")
            with source, target.open("xb") as output:
                shutil.copyfileobj(source, output, length=1024 * 1024)
            target.chmod(0o600)
            if file_sha256(target) != ARTIFACTS[relative][1]:
                raise ModelPreparationError("Model artifact checksum mismatch")
            found.add(relative)
    if found != set(ARTIFACTS):
        raise ModelPreparationError("Model archive is incomplete")


def prepare_model(destination, *, archive=None, downloader=download_archive):
    destination = Path(destination).absolute()
    if any(path.is_symlink() for path in (destination, *destination.parents)):
        raise ModelPreparationError("Model destination cannot contain symlinks")
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = destination.parent / ("." + destination.name + ".install.lock")
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        if validate_model(destination):
            return destination
        if destination.exists() and (not destination.is_dir() or any(destination.iterdir())):
            raise ModelPreparationError("Existing nonempty model directory failed verification; preserve it before retrying")
        with tempfile.TemporaryDirectory(prefix=".speech-model-", dir=destination.parent) as temporary:
            temporary = Path(temporary)
            temporary.chmod(0o700)
            package = Path(archive) if archive else temporary / "model.tar.bz2"
            if archive:
                if (package.is_symlink() or not package.is_file() or package.stat().st_size != ARCHIVE_BYTES
                        or file_sha256(package) != ARCHIVE_SHA256):
                    raise ModelPreparationError("Model archive checksum mismatch")
            else:
                downloader(package)
            staging = temporary / "verified"
            staging.mkdir(mode=0o700)
            extract_verified(package, staging)
            write_manifest(staging)
            # Atomic publication; no live path contains a partially downloaded model.
            os.replace(staging, destination)
        return destination
    finally:
        os.close(descriptor)


def main():
    parser = argparse.ArgumentParser(description="Prepare verified local speech recognition model")
    parser.add_argument("--destination", "--model-dir", type=Path, default=Path("data/speech-model"))
    parser.add_argument("--archive", type=Path, help="Use an already downloaded, checksum-verified official archive")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        path = prepare_model(args.destination, archive=args.archive)
    except (ModelPreparationError, OSError, tarfile.TarError) as exc:
        raise SystemExit(f"Speech model preparation failed ({type(exc).__name__}).") from None
    print(f"Verified speech model ready: {path}")


if __name__ == "__main__":
    main()
