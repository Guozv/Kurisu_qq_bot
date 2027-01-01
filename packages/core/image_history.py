"""Bounded image originals, isolated by conversation and referenced by opaque IDs."""
from __future__ import annotations

import base64
import fcntl
import hashlib
import os
import re
import secrets
import sqlite3
import stat
import time
from contextlib import closing, contextmanager
from pathlib import Path

from packages.core.media import MediaUnavailable, _decode_base64, _image_type

SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_images (
 scope TEXT NOT NULL, image_id TEXT NOT NULL, mime TEXT NOT NULL, size INTEGER NOT NULL,
 created_at REAL NOT NULL, accessed_at REAL NOT NULL,
 PRIMARY KEY(scope,image_id)
);
CREATE INDEX IF NOT EXISTS chat_images_age ON chat_images(created_at);
"""
IMAGE_ID = re.compile(r"[a-f0-9]{64}\Z")
SCOPE_KEY = re.compile(r"[1-9][0-9]*:(?:private|group):[1-9][0-9]*\Z")


class ImageHistory:
    def __init__(self, settings, db, *, clock=time.time):
        self.settings, self.db, self.clock = settings, db, clock
        self.root = Path(settings.data_dir).absolute() / "images"
        self.ttl = getattr(settings, "image_history_ttl_seconds", 7 * 86400)
        self.max_bytes = getattr(settings, "image_history_max_bytes", 256 * 1024 * 1024)
        self.max_images = getattr(settings, "image_history_max_images", 80)
        self.image_limit = getattr(settings, "media_max_image_bytes", 8 * 1024 * 1024)
        self.request_limit = getattr(settings, "media_max_images", 4)
        self.db.execute_script(SCHEMA)

    @staticmethod
    def _key(scope):
        key = scope.key
        if not isinstance(key, str) or SCOPE_KEY.fullmatch(key) is None:
            raise ValueError("A valid conversation scope is required")
        return key

    def _directory(self, key, *, create=False):
        directory = self.root / hashlib.sha256(key.encode()).hexdigest()
        if directory.is_symlink():
            raise OSError("Image cache directory is a symbolic link")
        if create:
            directory.mkdir(mode=0o700, exist_ok=True)
            directory.chmod(0o700)
        return directory

    @contextmanager
    def _locked(self):
        if any(part.is_symlink() for part in (self.root, *self.root.parents)):
            raise OSError("Image cache path is a symbolic link")
        self.root.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.root.chmod(0o700)
        descriptor = os.open(self.root / ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def _rows(self):
        conn = self.db.connect()
        try:
            return conn.execute("SELECT * FROM chat_images ORDER BY accessed_at,created_at,scope,image_id").fetchall()
        finally:
            conn.close()

    def _remove(self, rows):
        if not rows:
            return
        with self.db.transaction() as conn:
            conn.executemany("DELETE FROM chat_images WHERE scope=? AND image_id=?",
                             [(row["scope"], row["image_id"]) for row in rows])
        for row in rows:
            if IMAGE_ID.fullmatch(row["image_id"]) and SCOPE_KEY.fullmatch(row["scope"]):
                try:
                    (self._directory(row["scope"]) / row["image_id"]).unlink(missing_ok=True)
                except OSError:
                    # A failed deletion becomes an orphan for the next pass.
                    pass

    def unlink_detached(self, scope, image_ids):
        """A new upload of identical bytes may have reacquired a cache entry since recall."""
        key = self._key(scope)
        with self._locked(), closing(self.db.connect()) as conn:
            for image_id in image_ids:
                if not IMAGE_ID.fullmatch(image_id) or conn.execute(
                    "SELECT 1 FROM chat_images WHERE scope=? AND image_id=?", (key, image_id)
                ).fetchone():
                    continue
                (self._directory(key) / image_id).unlink(missing_ok=True)

    def _clean(self, now):
        rows = self._rows()
        expired = [row for row in rows if row["created_at"] <= now - self.ttl or row["created_at"] > now + 300]
        self._remove(expired)
        known = {(hashlib.sha256(row["scope"].encode()).hexdigest(), row["image_id"])
                 for row in self._rows()}
        # Recover files left between atomic publication and a committed metadata insert.
        for directory in self.root.iterdir():
            if directory.is_symlink() or not directory.is_dir() or IMAGE_ID.fullmatch(directory.name) is None:
                continue
            for path in directory.iterdir():
                if ((IMAGE_ID.fullmatch(path.name) or path.name.startswith(".tmp-"))
                        and (directory.name, path.name) not in known and not path.is_dir()):
                    path.unlink(missing_ok=True)
            if not any(directory.iterdir()):
                directory.rmdir()

    def _decode(self, image):
        try:
            url = image["image_url"]["url"]
            header, separator, _ = url.partition(",")
            if image.get("type") != "image_url" or not separator or not header.startswith("data:image/"):
                raise ValueError
            data = _decode_base64(url, self.image_limit)
            mime = _image_type(data)
            if header != f"data:{mime};base64":
                raise ValueError
            return hashlib.sha256(data).hexdigest(), mime, data
        except (KeyError, TypeError, AttributeError, ValueError):
            raise MediaUnavailable("图片历史数据无效，请重新发送原图。") from None

    def _write(self, directory, image_id, data):
        path = directory / image_id
        if path.is_symlink():
            raise OSError("Image cache file is a symbolic link")
        temporary = directory / (".tmp-" + secrets.token_hex(16))
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    def save(self, scope, images):
        key = self._key(scope)
        images = tuple(images)
        if len(images) > self.request_limit:
            raise MediaUnavailable("一次图片过多，请分批发送。")
        decoded = [self._decode(image) for image in images]
        if not decoded:
            return []
        unique = {image_id: (mime, data) for image_id, mime, data in decoded}
        if len(unique) > self.max_images or sum(len(data) for _, data in unique.values()) > self.max_bytes:
            raise MediaUnavailable("本次图片超过历史缓存容量，请减少图片或压缩后再发送。")
        now = self.clock()
        try:
            with self._locked():
                self._clean(now)
                rows = self._rows()
                existing_ids = {row["image_id"] for row in rows if row["scope"] == key}
                additional = sum(len(data) for image_id, (_, data) in unique.items()
                                 if image_id not in existing_ids)
                total = sum(row["size"] for row in rows) + additional
                count = len(existing_ids | unique.keys())
                evicted = []
                for row in rows:
                    if total <= self.max_bytes and count <= self.max_images:
                        break
                    if row["scope"] == key and row["image_id"] in unique:
                        continue
                    if total > self.max_bytes or row["scope"] == key:
                        evicted.append(row)
                        total -= row["size"]
                        count -= row["scope"] == key
                self._remove(evicted)
                directory = self._directory(key, create=True)
                for image_id, (_, data) in unique.items():
                    self._write(directory, image_id, data)
                with self.db.transaction() as conn:
                    conn.executemany(
                        "INSERT INTO chat_images VALUES(?,?,?,?,?,?) ON CONFLICT(scope,image_id) DO UPDATE SET "
                        "mime=excluded.mime,size=excluded.size,created_at=excluded.created_at,accessed_at=excluded.accessed_at",
                        [(key, image_id, mime, len(data), now, now) for image_id, (mime, data) in unique.items()],
                    )
            return [image_id for image_id, _, _ in decoded]
        except (OSError, sqlite3.Error):
            raise MediaUnavailable("图片历史暂时无法保存，请稍后重试。") from None

    def _read(self, key, row):
        path = self._directory(key) / row["image_id"]
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(descriptor)
            if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid()
                    or not 0 < info.st_size <= self.image_limit or info.st_size != row["size"]):
                return None
            with os.fdopen(descriptor, "rb") as stream:
                descriptor = None
                data = stream.read(self.image_limit + 1)
            if len(data) > self.image_limit or hashlib.sha256(data).hexdigest() != row["image_id"]:
                return None
            mime = _image_type(data)
            if mime != row["mime"]:
                return None
            return {"type": "image_url", "image_url": {
                "url": f"data:{mime};base64," + base64.b64encode(data).decode("ascii"),
            }}
        finally:
            if descriptor is not None:
                os.close(descriptor)

    def load(self, scope, ids):
        key = self._key(scope)
        requested = tuple(ids)[:self.request_limit]
        if not requested:
            return ()
        images, missing = [], []
        now = self.clock()
        try:
            with self._locked():
                self._clean(now)
                rows = {row["image_id"]: row for row in self._rows() if row["scope"] == key}
                loaded = []
                for image_id in requested:
                    if not isinstance(image_id, str) or IMAGE_ID.fullmatch(image_id) is None or image_id not in rows:
                        continue
                    row = rows[image_id]
                    try:
                        image = self._read(key, row)
                    except (OSError, MediaUnavailable):
                        image = None
                    if image is None:
                        missing.append(row)
                    else:
                        images.append(image)
                        loaded.append((now, key, image_id))
                self._remove(missing)
                with self.db.transaction() as conn:
                    conn.executemany("UPDATE chat_images SET accessed_at=? WHERE scope=? AND image_id=?", loaded)
        except (OSError, sqlite3.Error):
            return ()
        return tuple(images)

    def clear(self, scope):
        key = self._key(scope)
        try:
            with self._locked():
                self._remove([row for row in self._rows() if row["scope"] == key])
                self._clean(self.clock())
        except (OSError, sqlite3.Error):
            raise MediaUnavailable("图片历史暂时无法清理，请稍后重试。") from None

    def prune(self, scope, keep_ids):
        key = self._key(scope)
        keep = {image_id for image_id in keep_ids if isinstance(image_id, str) and IMAGE_ID.fullmatch(image_id)}
        try:
            with self._locked():
                self._remove([row for row in self._rows() if row["scope"] == key and row["image_id"] not in keep])
                self._clean(self.clock())
        except (OSError, sqlite3.Error):
            raise MediaUnavailable("图片历史暂时无法清理，请稍后重试。") from None
