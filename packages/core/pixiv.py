"""Scoped Pixiv illustration, ugoira and novel requests with persistent delivery records."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import stat
import time
from urllib.parse import parse_qs, urlsplit

import httpx

SCHEMA = """
CREATE TABLE IF NOT EXISTS pixiv_jobs (
 id INTEGER PRIMARY KEY, request_key TEXT NOT NULL UNIQUE, scope TEXT NOT NULL,
 bot_id INTEGER NOT NULL, user_id INTEGER NOT NULL, target_kind TEXT NOT NULL, target_id INTEGER NOT NULL,
 pid TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'illust', page INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL DEFAULT 'queued',
 attempts INTEGER NOT NULL DEFAULT 0, worker_id TEXT NOT NULL DEFAULT '', lease_until REAL NOT NULL DEFAULT 0,
 next_attempt REAL NOT NULL DEFAULT 0, cancel_requested INTEGER NOT NULL DEFAULT 0,
 error_code TEXT NOT NULL DEFAULT '', metadata TEXT NOT NULL DEFAULT '{}', delivery_key TEXT NOT NULL DEFAULT '',
 delivery_as_file INTEGER NOT NULL DEFAULT 0,
 original_requested INTEGER NOT NULL DEFAULT 0,
 created_at REAL NOT NULL, updated_at REAL NOT NULL, deadline REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS pixiv_jobs_waiting ON pixiv_jobs(state,next_attempt,id);
CREATE TABLE IF NOT EXISTS pixiv_cache (
 cache_key TEXT PRIMARY KEY, pid TEXT NOT NULL, page INTEGER NOT NULL, source_hash TEXT NOT NULL,
 relative_path TEXT NOT NULL, sha256 TEXT NOT NULL, size INTEGER NOT NULL, mime TEXT NOT NULL,
 created_at REAL NOT NULL, accessed_at REAL NOT NULL, expires_at REAL NOT NULL,
 variant TEXT NOT NULL DEFAULT 'ordinary', original_sha256 TEXT NOT NULL DEFAULT '',
 review_policy TEXT NOT NULL DEFAULT '', reviewed_at REAL NOT NULL DEFAULT 0,
 input_size INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS pixiv_job_files (
 job_id INTEGER NOT NULL, page INTEGER NOT NULL, cache_key TEXT NOT NULL, PRIMARY KEY(job_id,page)
);
CREATE INDEX IF NOT EXISTS pixiv_file_references ON pixiv_job_files(cache_key,job_id);
CREATE TABLE IF NOT EXISTS pixiv_tickets (
 token_hash TEXT PRIMARY KEY, job_id INTEGER NOT NULL, delivery_key TEXT NOT NULL,
 cache_key TEXT NOT NULL, expires_at REAL NOT NULL
);
"""

ERRORS = {
    "original_static": "-n 原图选项仅用于静态插画和漫画。",
    "qq_media": "QQ内核返回媒体传输失败，原图仍保存在缓存中。",
    "input": "请提供一个有效的 Pixiv PID、小说ID或作品链接，可在后面指定页码。",
    "auth": "等待 Pixiv 登录，请由主人更新服务器 Cookie 文件。",
    "restricted": "该作品分级受限，超出当前配置的处理范围。",
    "review_denied": "图片未通过非色情成人体态参考审核。",
    "review_uncertain": "无法确认图片符合非色情成人体态参考要求，请使用内容更明确的参考图。",
    "review_unavailable": "图片审核服务暂时不可用，请稍后重新提交。",
    "review_expired": "图片需要重新审核，请使用 /pixiv 重发 任务号。",
    "unknown_rating": "无法确认作品分级，暂不获取图片。",
    "nonpublic": "该作品当前不属于可下载的公开作品。",
    "unsupported": "该作品类型暂不支持。",
    "many_pages": "作品页数超过下载上限，请使用 /pixiv PID 页码 下载指定页。",
    "many_frames": "动图帧数超过下载上限，暂不获取该作品。",
    "novel_too_long": "小说正文超过下载上限，暂不获取该作品。",
    "page": "指定页码不在作品范围内。", "network": "Pixiv 网络暂时异常，可稍后重试。",
    "unavailable": "作品不存在、已删除或当前无法访问。", "too_large": "图片或作品合计大小超过下载上限。",
    "invalid_image": "图片格式、尺寸或完整性未通过校验。", "updated": "作品原图已更新，请重新提交 PID。",
    "timeout": "图片下载超过时间上限。", "storage": "图片缓存空间暂时不足。",
    "cancelled": "任务已取消。", "expired": "任务已过期。", "internal": "Pixiv 下载服务暂时异常。",
    "busy": "Pixiv 下载队列已满，请稍后提交。", "user_busy": "你的 Pixiv 排队或处理中任务已达到上限，可用 /pixiv 状态 查看，或 /pixiv 取消 任务号。",
}


class PixivError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(ERRORS.get(code, ERRORS["input"]))


UGOIRA_VARIANT = "ugoira-gif-v1"
NOVEL_VARIANT = "novel-v1"


def status_payload(job_id, text):
    """Build a merged-forward card for an asynchronous Pixiv status notice."""
    return json.dumps({"title": f"Pixiv 任务 #{job_id}", "nodes": [text]}, ensure_ascii=False)


def parse_source(argument):
    kind, pid, page = parse_work_source(argument)
    if kind != "illust":
        raise PixivError("input")
    return pid, page


def parse_work_source(argument, *, default_kind="illust"):
    if default_kind not in {"illust", "novel"}:
        raise PixivError("input")
    if not isinstance(argument, str) or not 1 <= len(argument.strip()) <= 6000:
        raise PixivError("input")
    value = argument.strip()
    kind = default_kind
    prefix = re.match(r"(?:novel|小说)\s+", value, re.I)
    if prefix:
        kind = "novel"
        value = value[prefix.end():]
    parts = value.rsplit(maxsplit=1)
    page = 0
    if len(parts) == 2 and re.fullmatch(r"[+-]?[0-9]+", parts[1]):
        if not re.fullmatch(r"[1-9][0-9]{0,5}", parts[1]):
            raise PixivError("input")
        value, page = parts[0], int(parts[1])
    if re.fullmatch(r"[1-9][0-9]{0,19}", value):
        if kind == "novel" and page:
            raise PixivError("input")
        return kind, value, page
    urls = list(dict.fromkeys(re.findall(r"https?://[^\s<>\"'，。！？、）)]+", value)))
    if len(urls) != 1:
        raise PixivError("input")
    try:
        url = urlsplit(urls[0])
        if (url.hostname not in {"www.pixiv.net", "pixiv.net"} or url.username or url.password
                or url.port not in {None, 80, 443}):
            raise PixivError("input")
        match = re.fullmatch(r"/(?:[a-z]{2}/)?artworks/([1-9][0-9]{0,19})/?", url.path)
        if match:
            if kind == "novel":
                raise PixivError("input")
            return "illust", match[1], page
        novel = re.fullmatch(r"/(?:[a-z]{2}/)?novel/([1-9][0-9]{0,19})/?", url.path)
        if novel:
            if page:
                raise PixivError("input")
            return "novel", novel[1], 0
        if url.path.rstrip("/").endswith("/novel/show.php"):
            identifiers = parse_qs(url.query).get("id", [])
            if len(identifiers) == 1 and re.fullmatch(r"[1-9][0-9]{0,19}", identifiers[0]):
                if page:
                    raise PixivError("input")
                return "novel", identifiers[0], 0
        old = parse_qs(url.query).get("illust_id", [])
        if url.path == "/member_illust.php" and len(old) == 1 and re.fullmatch(r"[1-9][0-9]{0,19}", old[0]):
            if kind == "novel":
                raise PixivError("input")
            return "illust", old[0], page
    except ValueError:
        pass
    raise PixivError("input")


SOURCE_ORIGINAL_VARIANT = "private-original-v1"
ORIGINAL_OPTION = re.compile(r"(?:^|\s)(?:-n|--原图|--original)(?=\s|$)")


def original_option(argument):
    if not isinstance(argument, str):
        raise PixivError("input")
    trimmed = argument.strip()
    matches = list(ORIGINAL_OPTION.finditer(trimmed))
    if not matches:
        return argument, False
    if len(matches) != 1 or matches[0].end() != len(trimmed):
        raise PixivError("input")
    return trimmed[:matches[0].start()].rstrip(), True


class PixivJobs:
    def __init__(self, settings, db, *, clock=time.time):
        self.settings, self.db, self.clock = settings, db, clock
        self.root = settings.data_dir / "pixiv"
        db.execute_script(SCHEMA)
        with db.transaction() as conn:
            job_fields = {row["name"] for row in conn.execute("PRAGMA table_info(pixiv_jobs)")}
            if "kind" not in job_fields:
                conn.execute("ALTER TABLE pixiv_jobs ADD COLUMN kind TEXT NOT NULL DEFAULT 'illust'")
            if "delivery_as_file" not in job_fields:
                conn.execute("ALTER TABLE pixiv_jobs ADD COLUMN delivery_as_file INTEGER NOT NULL DEFAULT 0")
            if "original_requested" not in job_fields:
                conn.execute("ALTER TABLE pixiv_jobs ADD COLUMN original_requested INTEGER NOT NULL DEFAULT 0")
            fields = {row["name"] for row in conn.execute("PRAGMA table_info(pixiv_cache)")}
            additions = {"variant": "TEXT NOT NULL DEFAULT 'ordinary'", "original_sha256": "TEXT NOT NULL DEFAULT ''",
                         "review_policy": "TEXT NOT NULL DEFAULT ''", "reviewed_at": "REAL NOT NULL DEFAULT 0",
                         "input_size": "INTEGER NOT NULL DEFAULT 0"}
            for name, definition in additions.items():
                if name not in fields:
                    conn.execute(f"ALTER TABLE pixiv_cache ADD COLUMN {name} {definition}")

    def enabled(self):
        return self.db.get_state("features", "pixiv", self.settings.pixiv_enabled)

    def original_allowed(self, job):
        scope = f"{job['bot_id']}:{job['target_kind']}:{job['target_id']}"
        return (job.get("original_requested") == 1 and job.get("kind", "illust") == "illust"
                and job.get("scope") == scope and self.permitted(job))

    def permitted(self, job):
        if job["bot_id"] != self.settings.bot_qq or not self.enabled():
            return False
        if job["target_kind"] == "private":
            return job["target_id"] == job["user_id"] == self.settings.owner_qq
        groups = self.db.get_state("access", "groups", self.settings.group_ids)
        return job["target_kind"] == "group" and job["target_id"] in groups

    def get(self, identifier, scope=None, conn=None):
        owned = conn is None
        conn = conn or self.db.connect()
        try:
            row = conn.execute("SELECT j.*,o.status AS delivery_status FROM pixiv_jobs j LEFT JOIN outbox o ON o.dedupe_key=j.delivery_key "
                               "WHERE j.id=?" + (" AND j.scope=?" if scope else ""), (identifier, scope) if scope else (identifier,)).fetchone()
            return dict(row) if row else None
        finally:
            if owned:
                conn.close()

    def submit(self, request, argument, *, default_kind="illust"):
        argument, original_requested = original_option(argument)
        kind, pid, page = parse_work_source(argument, default_kind=default_kind)
        scope = f"{request.bot_id}:{request.kind}:{request.target_id}"
        identity = [scope, request.user_id, request.message_id, request.message_time]
        key = hashlib.sha256(json.dumps(identity).encode()).hexdigest() if request.message_id is not None else secrets.token_hex(24)
        target = {"bot_id": request.bot_id, "user_id": request.user_id, "target_kind": request.kind, "target_id": request.target_id}
        if original_requested and kind != "illust":
            raise PixivError("original_static")
        if not self.permitted(target):
            raise PixivError("cancelled")
        now = self.clock()
        with self.db.transaction() as conn:
            prior = conn.execute("SELECT id FROM pixiv_jobs WHERE request_key=?", (key,)).fetchone()
            if prior:
                return prior["id"]
            self._check_limits(conn, request.user_id)
            cursor = conn.execute("INSERT INTO pixiv_jobs(request_key,scope,bot_id,user_id,target_kind,target_id,pid,kind,page,original_requested,created_at,updated_at,deadline) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                  (key, scope, request.bot_id, request.user_id, request.kind, request.target_id, pid, kind, page, int(original_requested), now, now, now + self.settings.pixiv_job_ttl))
            return cursor.lastrowid

    def _check_limits(self, conn, user_id, exclude_id=-1):
        rows = conn.execute("SELECT user_id FROM pixiv_jobs j LEFT JOIN outbox o ON o.dedupe_key=j.delivery_key "
                            "WHERE j.id!=? AND j.deadline>? AND (j.state IN ('queued','downloading') OR j.state='ready' AND o.status IN ('pending','sending'))",
                            (exclude_id, self.clock())).fetchall()
        if len(rows) >= self.settings.pixiv_max_pending:
            raise PixivError("busy") from None
        if sum(row["user_id"] == user_id for row in rows) >= self.settings.pixiv_user_max_pending:
            raise PixivError("user_busy") from None

    def status(self, scope, user_id, identifier=None):
        conn = self.db.connect()
        try:
            identifiers = [identifier] if identifier is not None else [r[0] for r in conn.execute(
                "SELECT id FROM pixiv_jobs WHERE scope=? AND user_id=? ORDER BY id DESC LIMIT 5", (scope, user_id))]
            jobs = [self.get(number, scope, conn) for number in identifiers]
        finally:
            conn.close()
        states = {"queued": "排队中", "downloading": "下载中", "failed": "下载失败", "cancelled": "已取消", "expired": "已过期"}
        deliveries = {"pending": "待发送", "sending": "发送中", "sent": "已完成", "uncertain": "发送待确认", "failed": "发送失败", "cancelled": "已取消", "expired": "交付已过期"}
        lines = []
        for job in jobs:
            if job is None:
                continue
            kind = job.get("kind") or "illust"
            ready = {"novel": "小说已准备", "ugoira": "动图已准备"}.get(kind, "图片已准备")
            label = deliveries.get(job["delivery_status"], ready) if job["state"] == "ready" else states[job["state"]]
            if job["delivery_status"] == "uncertain" and job["error_code"] == "qq_media":
                label = "QQ媒体传输失败"
            if job["state"] == "queued" and job["error_code"] == "auth":
                label = "等待 Pixiv 登录"
            if job["cancel_requested"] and job["state"] == "downloading":
                label = "正在取消"
            if kind == "novel":
                page = "小说"
            elif kind == "ugoira":
                page = "动图"
            elif job["page"]:
                page = f"P{job['page']}"
            else:
                page = "全部页"
            lines.append(f"Pixiv 任务 #{job['id']} {label}｜PID {job['pid']} {page}" +
                         (f"\n{ERRORS[job['error_code']]}" if job["error_code"] in ERRORS else ""))
        return "\n\n".join(lines) or "当前会话未找到对应 Pixiv 任务。"

    def cancel(self, identifier, scope, user_id):
        with self.db.transaction() as conn:
            job = self.get(identifier, scope, conn)
            if job is None:
                return "当前会话未找到该 Pixiv 任务。"
            if user_id not in {job["user_id"], self.settings.owner_qq}:
                return "任务发起者和主人可以取消任务。"
            if job["delivery_status"] == "sending":
                return "任务正在发送，请等待发送结果。"
            if job["state"] == "ready" and job["delivery_status"] == "sent":
                return "任务已经完成。"
            if job["state"] not in {"queued", "downloading", "ready"}:
                return "该任务已结束。"
            state = "downloading" if job["state"] == "downloading" else "cancelled"
            conn.execute("UPDATE pixiv_jobs SET state=?,cancel_requested=1,updated_at=? WHERE id=?", (state, self.clock(), identifier))
            conn.execute("UPDATE outbox SET status='cancelled' WHERE dedupe_key=? AND status='pending'", (job["delivery_key"],))
        return "取消请求已提交。" if state == "downloading" else "任务已取消。"

    def resend(self, identifier, scope, user_id, *, as_file=False):
        with self.db.transaction() as conn:
            job = self.get(identifier, scope, conn)
            if job is None:
                return "当前会话未找到该 Pixiv 任务。"
            if user_id not in {job["user_id"], self.settings.owner_qq}:
                return "任务发起者和主人可以重新发送。"
            if job["state"] in {"queued", "downloading"} or job["delivery_status"] in {"pending", "sending"}:
                return "任务正在处理或等待发送，可先查看状态。"
            if not self.permitted(job):
                return "该功能或当前会话权限已关闭。"
            files = self.files(identifier, conn)
            if not files:
                return "作品缓存已不可用，请重新提交。"
            metadata = json.loads(job["metadata"])
            if as_file and (len(files) != 1 or files[0]["variant"] != "ordinary"
                            or metadata.get("requires_obfuscation") or metadata.get("requires_review")):
                return "原图附件重发适用于普通单页插画。多页作品可先用 /pixiv PID 页码 获取指定页。"
            self._check_limits(conn, job["user_id"], identifier)
            conn.execute("UPDATE pixiv_jobs SET state='queued',attempts=0,worker_id='',lease_until=0,next_attempt=0,cancel_requested=0,error_code='',delivery_key='',delivery_as_file=?,deadline=?,updated_at=? WHERE id=?",
                         (int(as_file), self.clock() + self.settings.pixiv_job_ttl, self.clock(), identifier))
        return "原图附件重发已加入队列，将重新核验作品。" if as_file else "重新发送已加入队列，将重新核验作品分级及原图。"

    def claim(self, worker):
        now = self.clock()
        with self.db.transaction() as conn:
            conn.execute("UPDATE pixiv_jobs SET state='queued',worker_id='',lease_until=0 WHERE state='downloading' AND lease_until<=?", (now,))
            row = conn.execute("SELECT * FROM pixiv_jobs j WHERE state='queued' AND attempts<3 AND next_attempt<=? AND deadline>? AND cancel_requested=0 "
                               "AND NOT EXISTS(SELECT 1 FROM pixiv_jobs active WHERE active.state='downloading' AND active.lease_until>? AND active.pid=j.pid) ORDER BY id LIMIT 1", (now, now, now)).fetchone()
            if row is None:
                return None
            conn.execute("UPDATE pixiv_jobs SET state='downloading',attempts=attempts+1,worker_id=?,lease_until=?,updated_at=? WHERE id=?", (worker, now + 120, now, row["id"]))
            job = dict(row)
            job.update(state="downloading", attempts=job["attempts"] + 1, worker_id=worker)
            return job

    def heartbeat(self, job, conn=None):
        current = self.get(job["id"], conn=conn)
        if not current or current["deadline"] <= self.clock():
            raise PixivError("expired")
        if (current["worker_id"] != job["worker_id"] or current["state"] != "downloading"
                or current["cancel_requested"] or not self.permitted(current)):
            raise PixivError("cancelled")
        if conn is None:
            with self.db.transaction() as write:
                self.heartbeat(job, write)
        else:
            conn.execute("UPDATE pixiv_jobs SET lease_until=?,updated_at=? WHERE id=?", (self.clock() + 120, self.clock(), job["id"]))

    def defer(self, job, code="", delay=5):
        with self.db.transaction() as conn:
            conn.execute("UPDATE pixiv_jobs SET state='queued',attempts=MAX(0,attempts-1),worker_id='',lease_until=0,next_attempt=?,error_code=?,updated_at=? WHERE id=? AND worker_id=?",
                         (self.clock() + delay, code, self.clock(), job["id"], job["worker_id"]))

    def set_work(self, job, metadata):
        with self.db.transaction() as conn:
            self.heartbeat(job, conn)
            conn.execute("DELETE FROM pixiv_job_files WHERE job_id=?", (job["id"],))
            kind = metadata.get("kind")
            if kind in {"illust", "ugoira", "novel"}:
                conn.execute("UPDATE pixiv_jobs SET kind=?,metadata=? WHERE id=?",
                             (kind, json.dumps(metadata, ensure_ascii=False), job["id"]))
            else:
                conn.execute("UPDATE pixiv_jobs SET metadata=? WHERE id=?",
                             (json.dumps(metadata, ensure_ascii=False), job["id"]))

    def cache(self, key, conn=None):
        owned = conn is None
        conn = conn or self.db.connect()
        try:
            row = conn.execute("SELECT * FROM pixiv_cache WHERE cache_key=?", (key,)).fetchone()
            return dict(row) if row else None
        finally:
            if owned:
                conn.close()

    def file_path(self, cached):
        if not re.fullmatch(r"cache/[1-9][0-9]{0,19}-[a-f0-9]{64}\.(?:jpg|png|webp|gif|zip|txt)", cached["relative_path"]):
            raise PixivError("invalid_image")
        path = self.root.absolute() / cached["relative_path"]
        if any(parent.is_symlink() for parent in (path, *path.parents)):
            raise PixivError("invalid_image")
        info = path.stat()
        limit = self.settings.pixiv_max_image_bytes
        if cached["relative_path"].endswith(".zip"):
            if cached["mime"] != "application/zip" or cached["variant"] != "tomato-archive-v1" or cached["page"] != 0:
                raise PixivError("invalid_image")
            limit = self.settings.pixiv_max_job_bytes + 65536
        elif cached["relative_path"].endswith(".txt"):
            if cached["mime"] != "text/plain" or cached["variant"] != NOVEL_VARIANT:
                raise PixivError("invalid_image")
            limit = self.settings.pixiv_novel_max_bytes
        if not stat.S_ISREG(info.st_mode) or info.st_size != cached["size"] or not 0 < info.st_size <= limit:
            raise PixivError("invalid_image")
        return path

    def pin(self, job, cached):
        with self.db.transaction() as conn:
            self.heartbeat(job, conn)
            self.store_cache(conn, cached)
            conn.execute("INSERT OR REPLACE INTO pixiv_job_files VALUES(?,?,?)", (job["id"], cached["page"], cached["cache_key"]))

    @staticmethod
    def store_cache(conn, cached):
        fields = list(cached)
        updates = ",".join(f"{field}=excluded.{field}" for field in fields if field != "cache_key")
        conn.execute(f"INSERT INTO pixiv_cache({','.join(fields)}) VALUES({','.join('?' for _ in fields)}) ON CONFLICT(cache_key) DO UPDATE SET {updates}", list(cached.values()))

    def files(self, job_id, conn=None):
        owned = conn is None
        conn = conn or self.db.connect()
        try:
            return [dict(row) for row in conn.execute("SELECT c.* FROM pixiv_job_files f JOIN pixiv_cache c ON c.cache_key=f.cache_key WHERE f.job_id=? ORDER BY f.page", (job_id,))]
        finally:
            if owned:
                conn.close()

    def finish(self, job):
        with self.db.transaction() as conn:
            self.heartbeat(job, conn)
            files = self.files(job["id"], conn)
            key = f"pixiv:{job['id']}:result:{secrets.token_hex(8)}"
            metadata = json.loads(self.get(job["id"], conn=conn)["metadata"])
            if job.get("delivery_as_file") and (len(files) != 1 or files[0]["variant"] != "ordinary"
                                                  or metadata.get("requires_obfuscation") or metadata.get("requires_review")):
                raise PixivError("updated")
            kind = metadata.get("kind") or job.get("kind") or "illust"
            if kind == "novel":
                if (len(files) != 1 or files[0]["variant"] != NOVEL_VARIANT
                        or not 0 < files[0]["size"] <= self.settings.pixiv_novel_max_bytes):
                    raise PixivError("invalid_image")
                mode = "file"
            elif kind == "ugoira":
                if len(files) != 1 or files[0]["variant"] != UGOIRA_VARIANT:
                    raise PixivError("invalid_image")
                if sum(image["size"] for image in files) > self.settings.pixiv_max_image_bytes:
                    raise PixivError("too_large")
                mode = "image_forward"
            else:
                if not 1 <= len(files) <= self.settings.pixiv_max_pages:
                    raise PixivError("invalid_image")
                if sum(image["size"] for image in files) > self.settings.pixiv_max_job_bytes:
                    raise PixivError("too_large")
                mode = "image_forward"
                if job.get("delivery_as_file"):
                    mode = "file"
                # Multi-page deliveries are browsable in QQ. Keep the single-page file preference.
                if (len(files) == 1 and not self.original_allowed(job) and metadata.get("requires_review")
                        and self.settings.pixiv_review_delivery == "file"):
                    mode = "file"
            self.db.enqueue(key, job["target_kind"], job["target_id"], json.dumps({"job_id": job["id"], "delivery_key": key}),
                            job["deadline"], conn, message_format=mode)
            conn.execute("UPDATE pixiv_jobs SET state='ready',worker_id='',lease_until=0,error_code='',delivery_key=?,updated_at=? WHERE id=?", (key, self.clock(), job["id"]))

    def fail(self, job, code):
        if code == "auth":
            self.defer(job, code, 30)
            return
        retry = code == "network" and job["attempts"] < 3 and self.clock() + 60 < job["deadline"]
        state = "queued" if retry else "cancelled" if code == "cancelled" else "expired" if code == "expired" else "failed"
        with self.db.transaction() as conn:
            cursor = conn.execute("UPDATE pixiv_jobs SET state=?,worker_id='',lease_until=0,error_code=?,next_attempt=?,updated_at=? WHERE id=? AND worker_id=?",
                                  (state, code, self.clock() + 30 * job["attempts"], self.clock(), job["id"], job["worker_id"]))
            if cursor.rowcount and state == "failed" and self.permitted(job):
                text = f"Pixiv 任务 #{job['id']} 结束。{ERRORS.get(code, ERRORS['internal'])}"
                self.db.enqueue(f"pixiv:{job['id']}:error:{secrets.token_hex(8)}", job["target_kind"], job["target_id"],
                                status_payload(job["id"], text), job["deadline"], conn, message_format="forward")

    def reconcile(self):
        conn = self.db.connect()
        try:
            identifiers = [row[0] for row in conn.execute("SELECT id FROM pixiv_jobs WHERE state IN ('queued','downloading')")]
        finally:
            conn.close()
        for identifier in identifiers:
            with self.db.transaction() as write:
                job = self.get(identifier, conn=write)
                if job["state"] not in {"queued", "downloading"}:
                    continue
                code = "expired" if job["deadline"] <= self.clock() else "cancelled" if job["cancel_requested"] or not self.permitted(job) else ""
                if not code and job["attempts"] >= 3 and (job["state"] == "queued" or job["lease_until"] <= self.clock()):
                    code = "internal"
                if code:
                    state = "expired" if code == "expired" else "cancelled" if code == "cancelled" else "failed"
                    write.execute("UPDATE pixiv_jobs SET state=?,worker_id='',lease_until=0,error_code=?,cancel_requested=1 WHERE id=?", (state, code, identifier))
                    if state == "failed" and self.permitted(job):
                        text = f"Pixiv 任务 #{identifier} 结束。{ERRORS[code]}"
                        self.db.enqueue(f"pixiv:{identifier}:error:{secrets.token_hex(8)}", job["target_kind"], job["target_id"],
                                        status_payload(identifier, text), job["deadline"], write, message_format="forward")

    def protected_keys(self, conn=None):
        owned = conn is None
        conn = conn or self.db.connect()
        now = self.clock()
        try:
            return {row[0] for row in conn.execute(
                "SELECT f.cache_key FROM pixiv_job_files f JOIN pixiv_jobs j ON j.id=f.job_id LEFT JOIN outbox o ON o.dedupe_key=j.delivery_key "
                "WHERE j.state='downloading' AND j.lease_until>? OR j.state='ready' AND (o.status='sending' OR j.deadline>? AND o.status IN ('pending','uncertain')) "
                "UNION SELECT cache_key FROM pixiv_tickets WHERE expires_at>?", (now, now, now))}
        finally:
            if owned:
                conn.close()

    def delivery(self, outbox_id):
        conn = self.db.connect()
        try:
            row = conn.execute("SELECT * FROM outbox WHERE id=?", (outbox_id,)).fetchone()
        finally:
            conn.close()
        if row is None or row["message_format"] not in {"image", "image_forward", "file"} or row["status"] != "sending":
            raise PixivError("cancelled")
        try:
            payload = json.loads(row["body"])
            job = self.get(payload["job_id"])
            valid = (job and job["delivery_key"] == row["dedupe_key"] == payload["delivery_key"]
                     and row["target_kind"] == job["target_kind"] and row["target_id"] == job["target_id"])
        except (ValueError, TypeError, KeyError):
            raise PixivError("cancelled") from None
        if not valid or job["state"] != "ready" or job["cancel_requested"] or not self.permitted(job):
            raise PixivError("cancelled")
        if job["deadline"] <= self.clock():
            raise PixivError("expired")
        job["message_format"] = row["message_format"]
        return job

    def tickets(self, job, images=None):
        with self.db.transaction() as conn:
            current = self.get(job["id"], conn=conn)
            if current["delivery_key"] != job["delivery_key"] or current["cancel_requested"] or not self.permitted(current):
                raise PixivError("cancelled")
            result = []
            job_files = self.files(job["id"], conn)
            for image in images if images is not None else job_files:
                if image["variant"] == SOURCE_ORIGINAL_VARIANT and (
                        not self.original_allowed(current)
                        or not any(file["cache_key"] == image["cache_key"] for file in job_files)):
                    raise PixivError("cancelled")
                self.file_path(image)
                token = secrets.token_urlsafe(32)
                conn.execute("INSERT INTO pixiv_tickets VALUES(?,?,?,?,?)", (hashlib.sha256(token.encode()).hexdigest(), job["id"], job["delivery_key"], image["cache_key"], min(job["deadline"], self.clock() + 900)))
                result.append({"url": self.settings.pixiv_internal_url.rstrip("/") + "/media/" + token, "page": image["page"]})
            return result

    def ticket_file(self, token):
        if not re.fullmatch(r"[A-Za-z0-9_-]{40,64}", token):
            return None
        conn = self.db.connect()
        try:
            row = conn.execute("SELECT * FROM pixiv_tickets WHERE token_hash=? AND expires_at>?", (hashlib.sha256(token.encode()).hexdigest(), self.clock())).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        job = self.get(row["job_id"])
        if not job or job["cancel_requested"] or not self.permitted(job):
            return None
        cached = self.cache(row["cache_key"])
        if cached is None:
            return None
        if cached["variant"] == SOURCE_ORIGINAL_VARIANT and (
                not self.original_allowed(job) or job["state"] != "ready" or job["deadline"] <= self.clock()
                or job["delivery_key"] != row["delivery_key"]
                or not any(file["cache_key"] == row["cache_key"] for file in self.files(job["id"]))):
            return None
        if cached["variant"] not in {"ordinary", UGOIRA_VARIANT, NOVEL_VARIANT} and (
                not self.settings.pixiv_r18_review_enabled
                or not cached["review_policy"] or cached["reviewed_at"] + self.settings.pixiv_job_ttl <= self.clock()
                or not re.fullmatch(r"[a-f0-9]{64}", cached["original_sha256"])):
            return None
        try:
            return self.file_path(cached), cached["mime"]
        except (OSError, TypeError, PixivError):
            return None


class PixivClient:
    def __init__(self, settings, transport=None):
        self.settings, self.transport = settings, transport

    async def prepare(self, outbox_id):
        token = self.settings.pixiv_service_token.get_secret_value()
        if not token:
            raise PixivError("internal")
        try:
            async with httpx.AsyncClient(timeout=55, trust_env=False, transport=self.transport) as client:
                response = await client.post(self.settings.pixiv_internal_url.rstrip("/") + "/deliveries/prepare",
                                             headers={"Authorization": "Bearer " + token}, json={"outbox_id": outbox_id})
            payload = response.json()
            if response.status_code == 409 and isinstance(payload, dict) and payload.get("error") in ERRORS:
                raise PixivError(payload["error"])
            if response.status_code >= 500:
                raise PixivError("network")
            if response.status_code != 200 or not isinstance(payload, dict):
                raise PixivError("internal")
            images, caption = payload.get("images"), payload.get("caption")
            file = payload.get("file")
            if file is not None:
                if not isinstance(file, dict) or not isinstance(file.get("url"), str) or not isinstance(file.get("name"), str):
                    raise PixivError("invalid_image")
            elif not isinstance(images, list) or not 1 <= len(images) <= self.settings.pixiv_max_pages:
                raise PixivError("invalid_image")
            if not isinstance(caption, str):
                raise PixivError("invalid_image")
            return payload
        except httpx.HTTPError:
            raise PixivError("network") from None
        except (ValueError, TypeError) as exc:
            if isinstance(exc, PixivError):
                raise
            raise PixivError("internal") from None
