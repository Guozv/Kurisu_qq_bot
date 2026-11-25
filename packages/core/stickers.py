"""Opt-in, scoped QQ stickers without retaining chat text or CDN credentials."""
from __future__ import annotations

import asyncio
import hashlib
import re
import secrets
import time
from collections import deque
from contextlib import closing
from dataclasses import dataclass, field

import httpx

from packages.core.media import MediaRef, MediaService, MediaUnavailable, _decode_base64, extract_media
from packages.core.message_images import _segment, _segments
from packages.core.napcat import SendRejected, SendUncertain
from packages.core.outbound_media import MediaReply, normalize_image
from packages.core.reply_blacklist import GroupReplyBlacklist

MOODS = ("开心", "无奈", "惊讶", "难过", "困惑", "生气", "赞同", "害羞")
FACE_MOODS = {"0": "惊讶", "1": "无奈", "2": "害羞", "5": "难过", "7": "困惑", "11": "生气", "13": "开心",
              "14": "开心", "34": "困惑", "39": "无奈", "76": "赞同"}
MOOD_WORDS = {
    "开心": ("开心", "哈哈", "开心笑", "大笑", "笑哭", "高兴", "快乐", "龇牙", "呲牙", "可爱", "微笑"),
    "无奈": ("无奈", "无语", "捂脸", "摊手", "尴尬", "白眼", "汗"),
    "惊讶": ("惊讶", "震惊", "吃惊", "吓到", "目瞪口呆"),
    "难过": ("难过", "伤心", "哭", "流泪", "委屈"),
    "困惑": ("困惑", "疑问", "问号", "迷茫", "不解"),
    "生气": ("生气", "愤怒", "发火", "发怒"),
    "赞同": ("赞同", "点赞", "同意", "收到", "没问题", "加油"),
    "害羞": ("害羞", "脸红", "羞羞"),
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS sticker_assets (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 scope TEXT NOT NULL,
 digest TEXT NOT NULL,
 name TEXT NOT NULL,
 mood TEXT NOT NULL DEFAULT '',
 face_id TEXT,
 image BLOB,
 size INTEGER NOT NULL,
 manual INTEGER NOT NULL CHECK(manual IN (0,1)),
 seen_at REAL NOT NULL,
 picked_at REAL NOT NULL DEFAULT 0,
 UNIQUE(scope,digest),
 CHECK((face_id IS NULL) != (image IS NULL))
);
CREATE INDEX IF NOT EXISTS sticker_scope ON sticker_assets(scope,manual,seen_at,id);
CREATE INDEX IF NOT EXISTS sticker_expiry ON sticker_assets(manual,seen_at,id);
CREATE TABLE IF NOT EXISTS sticker_cooldown (scope TEXT PRIMARY KEY, picked_at REAL NOT NULL);
"""

QUEUE_LIMIT = 64
PER_MESSAGE_LIMIT = 2
AUTO_TTL = 30 * 86400
AUTO_COOLDOWN = 30
MAX_PER_SCOPE = 256
MAX_SCOPE_BYTES = 128 * 1024 * 1024
MAX_TOTAL_BYTES = 512 * 1024 * 1024
MAX_IMAGE_BYTES = 4 * 1024 * 1024
FACE_ID = re.compile(r"(?:0|[1-9][0-9]{0,3})\Z")
NAME = re.compile(r"[\w\-]{1,24}\Z")
MARKET_ID = re.compile(r"[a-fA-F0-9]{32}\Z")


class StickerError(ValueError):
    """Only bounded user-facing messages may escape the sticker library."""


def _mood(summary):
    if not isinstance(summary, str) or len(summary) > 120:
        return ""
    summary = summary.strip("[]【】（）() ")
    for mood, words in MOOD_WORDS.items():
        if summary in words:
            return mood
    matches = [m for m, words in MOOD_WORDS.items() if any(word in summary for word in words)]
    return matches[0] if len(matches) == 1 else ""


def _scoped(req):
    if (req.kind not in {"group", "private"} or any(type(x) is not int or not 0 < x < 2 ** 63 for x in
                                                     (req.bot_id, req.user_id, req.target_id))):
        raise StickerError("当前聊天不支持表情库。")
    return f"{req.bot_id}:{req.kind}:{req.target_id}"


@dataclass(frozen=True)
class _StickerCandidate:
    scope: str
    user_id: int
    group_id: int
    collection: str
    mood: str
    face_id: str | None = None
    ref: MediaRef | None = field(default=None, repr=False)


def _candidate(req, segment, scope, collection):
    kind, data = _segment(segment)
    if kind == "face":
        face_id = data.get("id")
        if type(face_id) is int:
            face_id = str(face_id)
        if isinstance(face_id, str) and FACE_ID.fullmatch(face_id) and int(face_id) <= 4096:
            return _StickerCandidate(scope, req.user_id, req.target_id, collection, FACE_MOODS.get(face_id, ""), face_id)
    # NapCat receives market stickers as image segments with extra metadata. Its
    # QQ-owned GIF endpoint can be derived without retaining the market-face key.
    emoji = data.get("emoji_id")
    if kind in {"mface", "image"} and isinstance(emoji, str) and MARKET_ID.fullmatch(emoji):
        url = f"https://gxh.vip.qq.com/club/item/parcel/item/{emoji[:2]}/{emoji}/raw300.gif"
        return _StickerCandidate(scope, req.user_id, req.target_id, collection, _mood(data.get("summary")),
                                 ref=MediaRef("image", url=url))
    subtype = data.get("sub_type")
    if kind == "image" and (type(subtype) is int and subtype == 1 or subtype == "1"):
        refs = extract_media([segment])
        if refs and _acceptable_ref(refs[0]):
            return _StickerCandidate(scope, req.user_id, req.target_id, collection, _mood(data.get("summary")), ref=refs[0])
    return None


def _acceptable_ref(ref):
    return (ref.kind == "image" and bool(ref.file_id or ref.url)
            and len(ref.url) <= 8192 and len(ref.file_id) <= 4096
            and not (ref.file_id.startswith(("base64:", "data:")) or ref.url.startswith(("base64:", "data:"))))


class StickerService:
    def __init__(self, settings, db, *, media=None, blacklist=None, clock=time.time):
        self.settings, self.db, self.clock = settings, db, clock
        self.media = media or MediaService(settings)
        self.blacklist = blacklist or GroupReplyBlacklist(db, settings.bot_qq)
        self.queue = deque(maxlen=QUEUE_LIMIT)
        self._last_cleanup = None
        self.db.execute_script(SCHEMA)

    def enabled(self):
        return bool(self.db.get_state("features", "sticker", getattr(self.settings, "sticker_enabled", True)))

    def _group(self, group_id, user_id):
        groups = self.db.get_state("access", "groups", self.settings.group_ids)
        return (group_id in groups and user_id != self.settings.bot_qq
                and not self.blacklist.blocked(group_id, user_id))

    def _allowed(self, req):
        if not self.enabled() or req.bot_id != self.settings.bot_qq or req.user_id == req.bot_id:
            return False
        if req.kind == "group":
            return self._group(req.target_id, req.user_id)
        return req.kind == "private" and req.target_id == req.user_id == self.settings.owner_qq

    def _require(self, req, *, owner=False):
        scope = _scoped(req)
        if not self._allowed(req):
            raise StickerError("当前聊天无权使用表情库，或功能已关闭。")
        if owner and req.user_id != self.settings.owner_qq:
            raise StickerError("只有主人可以管理表情库。")
        return scope

    def _collection(self, scope):
        collection = self.db.get_state("sticker_collect", scope, None)
        return collection if isinstance(collection, str) else None

    def set_collection(self, req, enabled):
        scope = self._require(req, owner=True)
        if req.kind != "group" or type(enabled) is not bool:
            raise StickerError("请在允许的群里使用 /表情 收集 on|off。")
        self.db.set_state("sticker_collect", scope, secrets.token_hex(8) if enabled else None)
        return "已开启本群表情收集，只收集之后发送的表情。" if enabled else "已关闭本群表情收集。"

    def offer(self, req, original_message):
        """Inspect live events without waiting for downloads or invoking a model."""
        if req.kind != "group" or len(self.queue) >= self.queue.maxlen:
            return
        try:
            scope = _scoped(req)
        except StickerError:
            return
        collection = self._collection(scope)
        if not collection or not self._allowed(req):
            return
        added = 0
        for segment in _segments(original_message):
            item = _candidate(req, segment, scope, collection)
            if item is not None and item not in self.queue:
                self.queue.append(item)
                added += 1
                if added >= PER_MESSAGE_LIMIT or len(self.queue) >= self.queue.maxlen:
                    break

    async def _download(self, ref):
        if not _acceptable_ref(ref):
            raise StickerError("无法读取这张 QQ 图片，请重新发送。")
        try:
            async with asyncio.timeout(20):
                item = await self.media._image(ref)
                data = _decode_base64(item["image_url"]["url"], MAX_IMAGE_BYTES)
                image = await asyncio.to_thread(normalize_image, data, animated=True)
        except MediaUnavailable as exc:
            raise StickerError(str(exc)) from None
        except (httpx.HTTPError, TimeoutError, SendRejected, SendUncertain, KeyError, ValueError, TypeError):
            raise StickerError("表情图片暂时无法读取，请稍后重试。") from None
        if not isinstance(image, bytes) or not 0 < len(image) <= MAX_IMAGE_BYTES:
            raise StickerError("表情图片过大，请压缩后添加。")
        return image

    def _storable(self, item):
        return (self.enabled() and self._collection(item.scope) == item.collection
                and self._group(item.group_id, item.user_id))

    async def tick(self):
        now = self.clock()
        if self._last_cleanup is None or now - self._last_cleanup >= 300:
            with self.db.transaction() as conn:
                self._expire(conn, now)
                conn.execute("DELETE FROM sticker_cooldown WHERE picked_at<=?", (now - AUTO_COOLDOWN,))
            self._last_cleanup = now
        if not self.queue:
            return
        if not self.enabled():
            self.queue.clear()
            return
        item = self.queue.popleft()
        if not self._storable(item):
            return
        try:
            image = await self._download(item.ref) if item.ref else None
            # Recheck inside the writer transaction, after potentially slow image IO.
            with self.db.transaction() as conn:
                if self._storable(item):
                    self._save(conn, item.scope, item.mood or "", item.mood, False,
                               image=image, face_id=item.face_id)
        except StickerError:
            # Collection is best effort and never emits a chat response.
            return

    @staticmethod
    def _expire(conn, now):
        conn.execute("DELETE FROM sticker_assets WHERE manual=0 AND seen_at<=?", (now - AUTO_TTL,))

    @staticmethod
    def _trim(conn, scope, size):
        victims = []
        scope_count, scope_bytes = conn.execute(
            "SELECT COUNT(*),COALESCE(SUM(size),0) FROM sticker_assets WHERE scope=?", (scope,)).fetchone()
        total = conn.execute("SELECT COALESCE(SUM(size),0) FROM sticker_assets").fetchone()[0]
        if scope_count >= MAX_PER_SCOPE or scope_bytes + size > MAX_SCOPE_BYTES:
            for row in conn.execute("SELECT id,size FROM sticker_assets WHERE scope=? AND manual=0 "
                                    "ORDER BY seen_at,id", (scope,)):
                victims.append(row["id"])
                scope_count -= 1
                scope_bytes -= row["size"]
                total -= row["size"]
                if scope_count < MAX_PER_SCOPE and scope_bytes + size <= MAX_SCOPE_BYTES:
                    break
        if scope_count >= MAX_PER_SCOPE or scope_bytes + size > MAX_SCOPE_BYTES:
            raise StickerError("本会话表情库已满，请由主人删除部分表情后再添加。")
        if total + size > MAX_TOTAL_BYTES:
            selected = set(victims)
            for row in conn.execute("SELECT id,size FROM sticker_assets WHERE manual=0 AND size>0 ORDER BY seen_at,id"):
                if row["id"] not in selected:
                    victims.append(row["id"])
                    total -= row["size"]
                if total + size <= MAX_TOTAL_BYTES:
                    break
        if total + size > MAX_TOTAL_BYTES:
            raise StickerError("表情库总容量已满，请先删除部分表情。")
        if victims:
            conn.executemany("DELETE FROM sticker_assets WHERE id=? AND manual=0", [(i,) for i in victims])

    def _save(self, conn, scope, name, mood, manual, *, image=None, face_id=None):
        if (image is None) == (face_id is None):
            raise StickerError("无法识别表情。")
        size = len(image) if image is not None else 0
        if image is not None and not 0 < size <= MAX_IMAGE_BYTES:
            raise StickerError("表情图片过大，请压缩后添加。")
        digest = ("i:" + hashlib.sha256(image).hexdigest()) if image is not None else f"f:{face_id}"
        now = self.clock()
        self._expire(conn, now)
        existing = conn.execute("SELECT id FROM sticker_assets WHERE scope=? AND digest=?", (scope, digest)).fetchone()
        if existing:
            if manual:
                conn.execute("UPDATE sticker_assets SET name=?,mood=?,manual=1,seen_at=? WHERE id=?",
                             (name, mood, now, existing["id"]))
            else:
                conn.execute("UPDATE sticker_assets SET seen_at=? WHERE id=?", (now, existing["id"]))
            return existing["id"]
        self._trim(conn, scope, size)
        return conn.execute("INSERT INTO sticker_assets(scope,digest,name,mood,face_id,image,size,manual,seen_at) "
                            "VALUES(?,?,?,?,?,?,?,?,?)", (scope, digest, name, mood, face_id, image, size,
                                                         int(manual), now)).lastrowid

    async def add(self, req, name, mood, ref):
        scope = self._require(req, owner=True)
        if not NAME.fullmatch(name):
            raise StickerError("名称请使用 1–24 个字母、数字、文字、下划线或短横线。")
        if mood and mood not in MOODS:
            raise StickerError("标签可选：" + "、".join(MOODS) + "。")
        image = await self._download(ref)
        with self.db.transaction() as conn:
            self._require(req, owner=True)
            return self._save(conn, scope, name, mood, True, image=image)

    def list(self, req):
        scope = self._require(req)
        with closing(self.db.connect()) as conn:
            return conn.execute("SELECT id,name,mood,manual,face_id FROM sticker_assets WHERE scope=? "
                                "AND (manual=1 OR seen_at>?) ORDER BY id DESC LIMIT 30",
                                (scope, self.clock() - AUTO_TTL)).fetchall()

    def mark(self, req, identifier, mood):
        scope = self._require(req, owner=True)
        if mood not in MOODS:
            raise StickerError("标签可选：" + "、".join(MOODS) + "。")
        with self.db.transaction() as conn:
            self._require(req, owner=True)
            return bool(conn.execute("UPDATE sticker_assets SET mood=? WHERE scope=? AND id=? "
                                     "AND (manual=1 OR seen_at>?)", (mood, scope, identifier,
                                                                     self.clock() - AUTO_TTL)).rowcount)

    def delete(self, req, identifier):
        scope = self._require(req, owner=True)
        with self.db.transaction() as conn:
            self._require(req, owner=True)
            return bool(conn.execute("DELETE FROM sticker_assets WHERE scope=? AND id=?",
                                     (scope, identifier)).rowcount)

    @staticmethod
    def _reply(row, text=""):
        face_id = int(row["face_id"]) if row["face_id"] is not None else None
        return MediaReply(text=text, image=row["image"], sticker=row["image"] is not None, face_id=face_id)

    def send(self, req, selector):
        scope = self._require(req)
        cutoff = self.clock() - AUTO_TTL
        with closing(self.db.connect()) as conn:
            rows = ()
            if re.fullmatch(r"[1-9][0-9]{0,18}", selector) and int(selector) < 2 ** 63:
                rows = conn.execute("SELECT image,face_id FROM sticker_assets WHERE scope=? AND id=? "
                                    "AND (manual=1 OR seen_at>?)", (scope, int(selector), cutoff)).fetchall()
            if not rows:
                rows = conn.execute("SELECT image,face_id FROM sticker_assets WHERE scope=? AND name=? "
                                    "AND (manual=1 OR seen_at>?) LIMIT 2", (scope, selector, cutoff)).fetchall()
        self._require(req)
        if len(rows) == 1:
            return self._reply(rows[0])
        if rows:
            return "有多个同名表情，请使用 /表情 列表 查 ID 后发送。"
        return "当前会话找不到该表情。"

    def labels(self, req):
        if not self._allowed(req):
            return ()
        scope = _scoped(req)
        with closing(self.db.connect()) as conn:
            rows = {row[0] for row in conn.execute("SELECT DISTINCT mood FROM sticker_assets WHERE scope=? "
                                                  "AND (manual=1 OR seen_at>?)", (scope, self.clock() - AUTO_TTL))}
        return tuple(mood for mood in MOODS if mood in rows)

    def decorate(self, req, text, mood):
        if not text or mood not in MOODS or not self._allowed(req):
            return text
        scope = _scoped(req)
        now = self.clock()
        with self.db.transaction() as conn:
            if not self._allowed(req):
                return text
            last = conn.execute("SELECT picked_at FROM sticker_cooldown WHERE scope=?", (scope,)).fetchone()
            if last is not None and 0 <= now - last[0] < AUTO_COOLDOWN:
                return text
            row = conn.execute("SELECT id,image,face_id FROM sticker_assets WHERE scope=? AND mood=? "
                               "AND (manual=1 OR seen_at>?) ORDER BY picked_at,id LIMIT 1",
                               (scope, mood, now - AUTO_TTL)).fetchone()
            if row is None:
                return text
            conn.execute("UPDATE sticker_assets SET picked_at=? WHERE id=?", (now, row["id"]))
            conn.execute("INSERT INTO sticker_cooldown VALUES(?,?) ON CONFLICT(scope) DO UPDATE SET "
                         "picked_at=excluded.picked_at", (scope, now))
            return self._reply(row, text)
