"""Scoped Bilibili requests, durable download jobs, cache references and tickets."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import stat
import time
from urllib.parse import parse_qs, urlsplit

SCHEMA = """
CREATE TABLE IF NOT EXISTS bili_jobs (
 id INTEGER PRIMARY KEY, request_key TEXT NOT NULL UNIQUE, scope TEXT NOT NULL,
 bot_id INTEGER NOT NULL, user_id INTEGER NOT NULL, target_kind TEXT NOT NULL, target_id INTEGER NOT NULL,
 source TEXT NOT NULL, bvid TEXT NOT NULL DEFAULT '', part INTEGER NOT NULL DEFAULT 1,
 state TEXT NOT NULL DEFAULT 'queued', attempts INTEGER NOT NULL DEFAULT 0,
 worker_id TEXT NOT NULL DEFAULT '', lease_until REAL NOT NULL DEFAULT 0,
 next_attempt REAL NOT NULL DEFAULT 0, cancel_requested INTEGER NOT NULL DEFAULT 0,
 cache_key TEXT NOT NULL DEFAULT '', delivery_key TEXT NOT NULL DEFAULT '',
 force_file INTEGER NOT NULL DEFAULT 0, error_code TEXT NOT NULL DEFAULT '',
 created_at REAL NOT NULL, updated_at REAL NOT NULL, deadline REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS bili_jobs_waiting ON bili_jobs(state,next_attempt,id);
CREATE TABLE IF NOT EXISTS bili_cache (
 cache_key TEXT PRIMARY KEY, bvid TEXT NOT NULL, part INTEGER NOT NULL, title TEXT NOT NULL,
 height INTEGER NOT NULL, size INTEGER NOT NULL, sha256 TEXT NOT NULL, playable INTEGER NOT NULL,
 duration REAL NOT NULL, relative_path TEXT NOT NULL, created_at REAL NOT NULL,
 accessed_at REAL NOT NULL, expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS bili_tickets (
 token_hash TEXT PRIMARY KEY, cache_key TEXT NOT NULL, job_id INTEGER NOT NULL,
 delivery_key TEXT NOT NULL, expires_at REAL NOT NULL
);
"""

ERRORS = {
    "cancelled": "任务已取消", "expired": "任务已过期", "network": "网络暂时异常，可稍后重新提交",
    "timeout": "下载超过时间上限", "too_large": "可用画质仍超过文件大小上限",
    "unavailable": "视频已失效或当前无法访问", "login": "该视频当前需要登录才能获取",
    "region": "该视频在当前地区无法获取", "no_format": "当前没有符合画质和大小要求的格式",
    "invalid_media": "下载结果未通过媒体校验", "storage": "存储空间暂时不足",
    "interrupted": "下载中断，正在恢复", "internal": "下载服务暂时异常",
}


BILI_STAGING = "bili_staging"  # No final OneBot action has started.


class BiliError(ValueError):
    def __init__(self, code, message=None):
        self.code = code
        super().__init__(message or ERRORS.get(code, "请提供一个有效的 B站视频链接或 BV号。"))


def parse_source(text):
    if not isinstance(text, str) or not 1 <= len(text.strip()) <= 6000:
        raise BiliError("input")
    urls = re.findall(r"https?://[^\s<>\"'，。！？、）)]+", text)
    urls = list(dict.fromkeys(urls))
    if urls:
        if len(urls) != 1:
            raise BiliError("input", "每次提交一个视频链接或 BV号。")
        try:
            parsed = urlsplit(urls[0])
            port = parsed.port
        except ValueError:
            raise BiliError("input") from None
        if (parsed.hostname not in {"bilibili.com", "www.bilibili.com", "m.bilibili.com", "b23.tv"}
                or parsed.username or parsed.password or port not in {None, 80, 443}):
            raise BiliError("input")
        if parsed.hostname == "b23.tv":
            if not re.fullmatch(r"/[A-Za-z0-9]{2,100}/?", parsed.path):
                raise BiliError("input")
            return "https://b23.tv" + parsed.path, "", 1
        part_values = parse_qs(parsed.query).get("p", ["1"])
        if len(part_values) != 1 or not re.fullmatch(r"[1-9][0-9]{0,4}", part_values[0]):
            raise BiliError("input", "分P编号应为从 1 开始的正整数。")
        part = int(part_values[0])
        match = re.fullmatch(r"/video/(BV[A-Za-z0-9]{10}|av[0-9]{1,20})/?", parsed.path, re.I)
        if not match:
            raise BiliError("input")
        identifier = match.group(1)
        if identifier[:2].lower() == "bv":
            identifier = "BV" + identifier[2:]
        return f"https://www.bilibili.com/video/{identifier}/?p={part}", identifier if identifier.startswith("BV") else "", part
    identifiers = list(dict.fromkeys(re.findall(r"(?<![A-Za-z0-9])(?i:BV)([A-Za-z0-9]{10})(?![A-Za-z0-9])", text)))
    if len(identifiers) != 1:
        raise BiliError("input")
    bvid = "BV" + identifiers[0]
    return f"https://www.bilibili.com/video/{bvid}/?p=1", bvid, 1


def cache_key(settings, bvid, part):
    return hashlib.sha256(f"{bvid}:{part}:{settings.bili_max_height}:{settings.bili_max_file_bytes}:mp4".encode()).hexdigest()


def safe_name(title, bvid, part):
    title = re.sub(r"[\\/:*?\"<>|\x00-\x1f\x7f]", "_", title).strip(" .")
    title = title.encode("utf-8")[:160].decode("utf-8", errors="ignore") or bvid
    return f"{title}_{bvid}_P{part}.mp4"


class BiliJobs:
    def __init__(self, settings, db, *, clock=time.time):
        self.settings, self.db, self.clock = settings, db, clock
        self.root = settings.data_dir / "bilibili"
        db.execute_script(SCHEMA)

    def enabled(self):
        return self.db.get_state("features", "bili", self.settings.bili_enabled)

    def permitted(self, job):
        if job["bot_id"] != self.settings.bot_qq or not self.enabled():
            return False
        if job["target_kind"] == "private":
            return job["target_id"] == job["user_id"] == self.settings.owner_qq
        groups = self.db.get_state("access", "groups", self.settings.group_ids)
        return job["target_kind"] == "group" and job["target_id"] in groups

    def submit(self, request, argument):
        scope = f"{request.bot_id}:{request.kind}:{request.target_id}"
        source, bvid, part = parse_source(argument)
        now = self.clock()
        identity = [scope, request.user_id, request.message_id, request.message_time]
        request_key = hashlib.sha256(json.dumps(identity).encode()).hexdigest() if request.message_id is not None else secrets.token_hex(24)
        prospective = {"bot_id": request.bot_id, "user_id": request.user_id, "target_kind": request.kind, "target_id": request.target_id}
        if not self.permitted(prospective):
            raise BiliError("access", "请在主人私聊或已允许的群中提交任务。")
        with self.db.transaction() as conn:
            prior = conn.execute("SELECT id FROM bili_jobs WHERE request_key=?", (request_key,)).fetchone()
            if prior:
                return prior["id"]
            unfinished = conn.execute("SELECT user_id FROM bili_jobs j LEFT JOIN outbox o ON o.dedupe_key=j.delivery_key "
                                      "WHERE j.deadline>? AND j.state IN ('queued','downloading','ready') "
                                      "AND (j.state!='ready' OR o.status IN ('pending','sending','uncertain'))", (now,)).fetchall()
            if len(unfinished) >= self.settings.bili_max_pending:
                raise BiliError("busy", "下载队列已满，请稍后再提交。")
            if sum(row["user_id"] == request.user_id for row in unfinished) >= self.settings.bili_user_max_pending:
                raise BiliError("busy", "你的未完成任务已达到上限，可先查看状态或取消任务。")
            cursor = conn.execute("INSERT INTO bili_jobs(request_key,scope,bot_id,user_id,target_kind,target_id,source,bvid,part,cache_key,created_at,updated_at,deadline) "
                                  "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", (request_key, scope, request.bot_id, request.user_id,
                                  request.kind, request.target_id, source, bvid, part, cache_key(self.settings, bvid, part) if bvid else "",
                                  now, now, now + self.settings.bili_job_ttl))
            return cursor.lastrowid

    def get(self, identifier, scope=None, conn=None):
        owned = conn is None
        conn = conn or self.db.connect()
        try:
            row = conn.execute("SELECT j.*,o.status AS delivery_status,o.last_error AS delivery_error FROM bili_jobs j LEFT JOIN outbox o ON o.dedupe_key=j.delivery_key "
                               "WHERE j.id=?" + (" AND j.scope=?" if scope else ""), (identifier, scope) if scope else (identifier,)).fetchone()
            return dict(row) if row else None
        finally:
            if owned:
                conn.close()

    def status(self, scope, user_id, identifier=None):
        if identifier is not None:
            jobs = [self.get(identifier, scope)]
        else:
            conn = self.db.connect()
            try:
                ids = conn.execute("SELECT id FROM bili_jobs WHERE scope=? AND user_id=? ORDER BY id DESC LIMIT 5", (scope, user_id)).fetchall()
                jobs = [self.get(row["id"], scope, conn) for row in ids]
            finally:
                conn.close()
        labels = {"queued": "排队中", "downloading": "下载中", "failed": "下载失败", "cancelled": "已取消", "expired": "已过期"}
        deliveries = {"pending": "待发送", "sending": "发送中", "sent": "已完成", "uncertain": "发送待确认", "failed": "发送失败", "cancelled": "已取消", "expired": "交付已过期"}
        lines = []
        for job in jobs:
            if not job:
                continue
            label = deliveries.get(job["delivery_status"], "文件已准备") if job["state"] == "ready" else labels[job["state"]]
            if job["cancel_requested"] and job["state"] == "downloading":
                label = "正在取消"
            detail = ERRORS.get(job["error_code"], "")
            if job["state"] == "ready" and job["delivery_status"] == "failed":
                detail = {"bili_invalid_media": "缓存媒体未通过完整性校验。", "bili_too_large": "媒体超过投递上限。",
                          "bili_source_refused": "协议端拒绝了媒体来源。",
                          "onebot_rejected": "媒体准备或投递被拒绝。"}.get(job["delivery_error"], detail)
            lines.append(f"任务 #{job['id']} {label}｜{job['bvid'] or '短链解析'} P{job['part']}" + (f"\n{detail}" if detail else ""))
        return "\n\n".join(lines) or "当前会话未找到对应任务。"

    def cancel(self, identifier, scope, user_id):
        with self.db.transaction() as conn:
            job = self.get(identifier, scope, conn)
            if not job:
                return "当前会话未找到该任务。"
            if user_id not in {job["user_id"], self.settings.owner_qq}:
                return "任务发起者和主人可以取消任务。"
            if job["delivery_status"] == "sending" and job["delivery_error"] != BILI_STAGING:
                return "任务正在发送，请等待发送结果。"
            if job["state"] == "ready" and job["delivery_status"] == "sent":
                return "任务已经完成。"
            if job["state"] not in {"queued", "downloading", "ready"}:
                return self.status(scope, user_id, identifier)
            state = "downloading" if job["state"] == "downloading" else "cancelled"
            conn.execute("UPDATE bili_jobs SET cancel_requested=1,state=?,updated_at=? WHERE id=?", (state, self.clock(), identifier))
            conn.execute("UPDATE outbox SET status='cancelled',last_error=NULL WHERE dedupe_key=? "
                         "AND (status='pending' OR (status='sending' AND last_error=?))",
                         (job["delivery_key"], BILI_STAGING))
            return "取消请求已提交。" if state == "downloading" else "任务已取消。"

    def _cache(self, key, conn=None):
        owned = conn is None
        conn = conn or self.db.connect()
        try:
            row = conn.execute("SELECT * FROM bili_cache WHERE cache_key=?", (key,)).fetchone()
            return dict(row) if row else None
        finally:
            if owned:
                conn.close()

    def file_path(self, cached):
        if not re.fullmatch(r"cache/[a-f0-9]{64}\.mp4", cached["relative_path"]):
            raise BiliError("invalid_media")
        root = self.root.absolute()
        path = root / cached["relative_path"]
        if any(part.is_symlink() for part in (path, path.parent, root, *root.parents)):
            raise BiliError("invalid_media")
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_size != cached["size"] or not 0 < info.st_size <= self.settings.bili_max_file_bytes:
            raise BiliError("invalid_media")
        return path

    def cached(self, key):
        value = self._cache(key)
        if value is None or value["expires_at"] <= self.clock():
            return None
        try:
            self.file_path(value)
        except (OSError, BiliError):
            return None
        return value

    def resend(self, identifier, scope, user_id, force_file=False):
        now = self.clock()
        with self.db.transaction() as conn:
            job = self.get(identifier, scope, conn)
            if not job:
                return "当前会话未找到该任务。"
            if user_id not in {job["user_id"], self.settings.owner_qq}:
                return "任务发起者和主人可以重新发送。"
            if job["delivery_status"] in {"pending", "sending"}:
                return "任务正在等待或执行发送，可先查看状态。"
            cached = self._cache(job["cache_key"], conn)
            if cached is None or cached["expires_at"] <= now:
                return "原文件已过期，请重新提交视频链接或 BV号。"
            try:
                self.file_path(cached)
            except (OSError, BiliError):
                return "原文件当前不可用，请重新提交视频。"
            if not self.permitted(job):
                return "该功能或当前会话权限已关闭。"
            conn.execute("UPDATE bili_jobs SET force_file=?,deadline=?,cancel_requested=0 WHERE id=?", (int(force_file), now + self.settings.bili_job_ttl, identifier))
            job.update(force_file=int(force_file), deadline=now + self.settings.bili_job_ttl, cancel_requested=0)
            self._enqueue(conn, job, cached)
        return "重新发送已加入队列。"

    def _enqueue(self, conn, job, cached):
        delivery = f"bili:{job['id']}:result:{secrets.token_hex(8)}"
        mode = "video" if cached["playable"] and cached["size"] <= self.settings.bili_video_max_bytes and not job["force_file"] else "file"
        body = json.dumps({"job_id": job["id"], "delivery_key": delivery})
        self.db.enqueue(delivery, job["target_kind"], job["target_id"], body, job["deadline"], conn, message_format=mode)
        conn.execute("UPDATE bili_jobs SET state='ready',cache_key=?,bvid=?,part=?,delivery_key=?,worker_id='',lease_until=0,error_code='',updated_at=? WHERE id=?",
                     (cached["cache_key"], cached["bvid"], cached["part"], delivery, self.clock(), job["id"]))

    def claim(self, worker):
        now = self.clock()
        with self.db.transaction() as conn:
            conn.execute("UPDATE bili_jobs SET state='queued',worker_id='',lease_until=0,error_code='interrupted' WHERE state='downloading' AND lease_until<=?", (now,))
            row = conn.execute("SELECT * FROM bili_jobs j WHERE state='queued' AND attempts<3 AND next_attempt<=? AND deadline>? AND cancel_requested=0 "
                               "AND NOT EXISTS(SELECT 1 FROM bili_jobs active WHERE active.state='downloading' AND active.lease_until>? "
                               "AND j.cache_key!='' AND active.cache_key=j.cache_key) ORDER BY id LIMIT 1", (now, now, now)).fetchone()
            if not row:
                return None
            conn.execute("UPDATE bili_jobs SET state='downloading',worker_id=?,lease_until=?,attempts=attempts+1,updated_at=? WHERE id=?", (worker, now + 120, now, row["id"]))
            job = dict(row)
            job.update(state="downloading", worker_id=worker, lease_until=now + 120, attempts=job["attempts"] + 1)
            return job

    def heartbeat(self, job_id, worker):
        job = self.get(job_id)
        if (not job or job["worker_id"] != worker or job["state"] != "downloading" or job["cancel_requested"]
                or job["deadline"] <= self.clock() or not self.permitted(job)):
            raise BiliError("cancelled" if job and job["cancel_requested"] else "expired" if job and job["deadline"] <= self.clock() else "cancelled")
        with self.db.transaction() as conn:
            conn.execute("UPDATE bili_jobs SET lease_until=?,updated_at=? WHERE id=? AND worker_id=?", (self.clock() + 120, self.clock(), job_id, worker))

    def resolved(self, job, source, bvid, part):
        key = cache_key(self.settings, bvid, part)
        with self.db.transaction() as conn:
            conn.execute("UPDATE bili_jobs SET source=?,bvid=?,part=?,cache_key=? WHERE id=? AND worker_id=?",
                         (source, bvid, part, key, job["id"], job["worker_id"]))
        job.update(source=source, bvid=bvid, part=part, cache_key=key)

    def wait(self, job):
        with self.db.transaction() as conn:
            conn.execute("UPDATE bili_jobs SET state='queued',worker_id='',lease_until=0,attempts=MAX(0,attempts-1),next_attempt=? WHERE id=? AND worker_id=?",
                         (self.clock() + 5, job["id"], job["worker_id"]))

    def finish(self, job, cached):
        self.heartbeat(job["id"], job["worker_id"])
        with self.db.transaction() as conn:
            current = self.get(job["id"], conn=conn)
            if current["cancel_requested"] or current["worker_id"] != job["worker_id"]:
                raise BiliError("cancelled")
            fields = list(cached)
            updates = ",".join(f"{field}=excluded.{field}" for field in fields if field != "cache_key")
            conn.execute(f"INSERT INTO bili_cache({','.join(fields)}) VALUES({','.join('?' for _ in fields)}) "
                         f"ON CONFLICT(cache_key) DO UPDATE SET {updates}", list(cached.values()))
            self._enqueue(conn, current, cached)

    def fail(self, job, code):
        now = self.clock()
        retry = code == "network" and job["attempts"] < 3 and now + 60 < job["deadline"]
        state = "queued" if retry else "cancelled" if code == "cancelled" else "expired" if code == "expired" else "failed"
        with self.db.transaction() as conn:
            cursor = conn.execute("UPDATE bili_jobs SET state=?,error_code=?,worker_id='',lease_until=0,next_attempt=?,updated_at=? WHERE id=? AND worker_id=?",
                                  (state, code, now + 30 * job["attempts"], now, job["id"], job["worker_id"]))
            if cursor.rowcount and not retry and state == "failed" and self.permitted(job):
                self.db.enqueue(f"bili:{job['id']}:error", job["target_kind"], job["target_id"],
                                f"任务 #{job['id']} 下载失败。{ERRORS.get(code, ERRORS['internal'])}", job["deadline"], conn)

    def delivery_job(self, row, conn=None):
        payload = json.loads(row["body"])
        job = self.get(payload["job_id"], conn=conn)
        if (not job or job["delivery_key"] != row["dedupe_key"] or payload["delivery_key"] != row["dedupe_key"]
                or job["target_kind"] != row["target_kind"] or job["target_id"] != row["target_id"]
                or job["state"] != "ready" or job["cancel_requested"] or not self.permitted(job)):
            raise BiliError("cancelled")
        if job["deadline"] <= self.clock():
            raise BiliError("expired")
        return job

    def media_ticket(self, row):
        return self.prepare_media(row)[:3]

    def prepare_media(self, row):
        job = self.delivery_job(row)
        cached = self._cache(job["cache_key"])
        if not cached:
            raise BiliError("invalid_media")
        self.file_path(cached)
        token = secrets.token_urlsafe(32)
        with self.db.transaction() as conn:
            conn.execute("INSERT INTO bili_tickets VALUES(?,?,?,?,?)", (hashlib.sha256(token.encode()).hexdigest(), job["cache_key"], job["id"], job["delivery_key"], min(job["deadline"], self.clock() + 900)))
        url = self.settings.bili_internal_url.rstrip("/") + "/media/" + token
        caption = (f"任务 #{job['id']} {cached['title']}\n{cached['bvid']} P{cached['part']} · {cached['height']}p · "
                   f"{cached['size'] / 1024 ** 2:.1f} MB\nhttps://www.bilibili.com/video/{cached['bvid']}/?p={cached['part']}")
        return url, safe_name(cached["title"], cached["bvid"], cached["part"]), caption, cached["size"], cached["sha256"]

    def ticket_file(self, token):
        if not re.fullmatch(r"[A-Za-z0-9_-]{40,64}", token):
            return None
        conn = self.db.connect()
        try:
            row = conn.execute("SELECT * FROM bili_tickets WHERE token_hash=? AND expires_at>?", (hashlib.sha256(token.encode()).hexdigest(), self.clock())).fetchone()
        finally:
            conn.close()
        if not row:
            return None
        job = self.get(row["job_id"])
        if not job or not self.permitted(job) or job["cancel_requested"]:
            return None
        cached = self._cache(row["cache_key"])
        if not cached:
            return None
        try:
            return self.file_path(cached)
        except (OSError, BiliError):
            return None

    def reconcile(self):
        now = self.clock()
        conn = self.db.connect()
        try:
            rows = [dict(row) for row in conn.execute("SELECT * FROM bili_jobs WHERE state IN ('queued','downloading')")]
        finally:
            conn.close()
        for candidate in rows:
            with self.db.transaction() as write:
                job = self.get(candidate["id"], conn=write)
                if not job or job["state"] not in {"queued", "downloading"}:
                    continue
                code = "expired" if job["deadline"] <= now else "cancelled" if job["cancel_requested"] or not self.permitted(job) else ""
                if not code and job["attempts"] >= 3 and (job["state"] == "queued" or job["lease_until"] <= now):
                    code = "internal"
                if not code:
                    continue
                state = "expired" if code == "expired" else "cancelled" if code == "cancelled" else "failed"
                write.execute("UPDATE bili_jobs SET state=?,cancel_requested=1,error_code=?,worker_id='',lease_until=0,updated_at=? WHERE id=?", (state, code, now, job["id"]))
                if state == "failed" and self.permitted(job):
                    self.db.enqueue(f"bili:{job['id']}:error", job["target_kind"], job["target_id"],
                                    f"任务 #{job['id']} 下载失败。{ERRORS[code]}", job["deadline"], write)

    def protected_cache_keys(self, exclude_job=None, conn=None):
        now = self.clock()
        owned = conn is None
        conn = conn or self.db.connect()
        try:
            rows = conn.execute("SELECT j.cache_key FROM bili_jobs j LEFT JOIN outbox o ON o.dedupe_key=j.delivery_key "
                                "WHERE j.id!=? AND (j.state='downloading' AND j.lease_until>? OR j.state='ready' "
                                "AND (o.status='sending' OR j.deadline>? AND o.status IN ('pending','uncertain'))) "
                                "UNION SELECT cache_key FROM bili_tickets WHERE expires_at>? AND job_id!=?", (exclude_job or -1, now, now, now, exclude_job or -1))
            return {row[0] for row in rows if row[0]}
        finally:
            if owned:
                conn.close()
