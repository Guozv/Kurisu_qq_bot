import asyncio
import json
import logging
import time
from contextlib import closing

from packages.core import ai_daily_delivery, personal_delivery
from packages.core.bilibili import BILI_STAGING, BiliError, BiliJobs
from packages.core.cs_screenshots import original_cs_package
from packages.core.napcat import SendRejected, SendUncertain, TempSessionUnavailable, require_receipt
from packages.core.pixiv import ERRORS as PIXIV_ERRORS
from packages.core.pixiv import PixivClient, PixivError, PixivJobs, status_payload
from packages.core.reply_blacklist import GroupReplyBlacklist
from packages.core.hustrun import HustStore
from packages.core.tibo import delivery_allowed as tibo_delivery_allowed

MEDIA_FORMATS = {"video", "file", "image", "image_forward"}


def _notice_text(key, text):
    """Migrate bot-authored hints from already queued or independently produced notices."""
    parts = key.split(":")
    if len(parts) == 4 and parts[0] == "ddl" and all(part.isdecimal() for part in parts[1:]):
        suffix = f"\n完成后发送 /ddl done {parts[1]}"
        if text.endswith(suffix):
            return text.removesuffix(suffix) + f"\n完成后发送 #ddl done {parts[1]}"
    if len(parts) >= 4 and parts[0] == "pixiv" and parts[1].isdecimal() and parts[2] == "error":
        heading = f"Pixiv 任务 #{parts[1]} 结束。"
        for message in PIXIV_ERRORS.values():
            if "#pixiv " in message and text == heading + message.replace("#pixiv ", "/pixiv "):
                return heading + message
    return text


class Dispatcher:
    def __init__(self, settings, db, client, *, cs_results=None):
        self.settings, self.db, self.client = settings, db, client
        self.cs_results = cs_results
        self.media_task = None
        self._media_row_id = None
        self._interrupted = set()
        self.pixiv_client = PixivClient(settings)
        self.blacklist = GroupReplyBlacklist(db, getattr(settings, "bot_qq", 0))
        self.hustrun = HustStore(settings, db)
        self.relay_cache = None
        self.rate_lock = asyncio.Lock()
        self.next_send = 0
        db.execute_script(personal_delivery.SCHEMA)
        with db.transaction() as conn:
            self._recover_sending(conn)

    @staticmethod
    def _recover_sending(conn, row_id=None):
        # A committed staging marker proves the final QQ action was never issued.
        where = " WHERE status='sending'" + (" AND id=?" if row_id is not None else "")
        ids = () if row_id is None else (row_id,)
        conn.execute("UPDATE outbox SET status=CASE WHEN attempts<3 THEN 'pending' ELSE 'failed' END,"
                     "last_error='bili_stage_interrupted',next_attempt=?" + where + " AND last_error=?",
                     (time.time() + 30, *ids, BILI_STAGING))
        conn.execute("UPDATE outbox SET status='uncertain',last_error='interrupted_send'" + where, ids)

    def permitted(self, row):
        feature = row["dedupe_key"].split(":", 1)[0]
        if feature in {"agentprogress", "agentfailure"}:
            from packages.core.agent_store import allowed_notice
            return (self.db.get_state("features", "personal_agent", True)
                    and allowed_notice(self.settings, self.db, row))
        if feature == "personal":
            return personal_delivery.allowed(self.settings, self.db, row)
        if feature == "geminimail":
            from packages.core.gemini_mail import allowed
            return allowed(self.settings,self.db,row)
        if feature == "hustrun":
            return self.hustrun.notification_allowed(row)
        if feature == "relay":
            from .relay_cache import RelayCache
            from .relay_delivery import permitted
            if self.relay_cache is None:
                self.relay_cache = RelayCache(self.settings)
            return permitted(self.settings, self.db, self.relay_cache, row)
        if feature == "quiz":
            from packages.core.quiz import delivery_allowed
            return row["target_kind"] == "group" and delivery_allowed(self.settings, self.db, row)
        if feature == "cs":
            return self.cs_results is not None and self.cs_results.delivery_allowed(row)
        if feature == ai_daily_delivery.FEATURE:
            return ai_daily_delivery.allowed(self.settings, self.db, row)
        if feature == "tibo":
            return tibo_delivery_allowed(self.settings, self.db, row)
        allowed = self.db.get_state("access", "groups", self.settings.group_ids)
        permitted = ((row["target_kind"] == "private" and row["target_id"] == self.settings.owner_qq)
                     or (row["target_kind"] == "group" and row["target_id"] in allowed and feature in {"steam", "bili", "pixiv"}))
        enabled = self.db.get_state("features", feature, getattr(self.settings, feature + "_enabled", True))
        if not permitted or not enabled:
            return False
        if row["target_kind"] == "group" and row["dedupe_key"].startswith(("steam:digest:", "steam:new:")):
            # An automatic bulletin may already be waiting for a send slot when the group unsubscribes.
            with closing(self.db.connect()) as conn:
                if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='steam_subscriptions'").fetchone():
                    return False
                if not conn.execute(
                    "SELECT 1 FROM steam_subscriptions WHERE target_kind='group' AND target_id=?", (row["target_id"],)
                ).fetchone():
                    return False
        return row["target_kind"] != "group" or self.blacklist.notification_allowed(row["dedupe_key"], row["target_id"])

    def _expire(self, conn, now):
        expired = conn.execute(
            "SELECT body FROM outbox WHERE status='pending' AND expires_at<=? "
            "AND dedupe_key LIKE 'personal:%:brief'", (now,)
        ).fetchall()
        conn.execute("UPDATE outbox SET status='expired' WHERE status='pending' AND expires_at<=?", (now,))
        if expired:
            from packages.core.personal_briefing import recover_reminders
            for row in expired:
                recover_reminders(self.settings,self.db,conn,row)

    def _repair_receipts(self):
        # Repair only our interrupted rows. Another upload may still own its row.
        if not self._interrupted:
            return
        with self.db.transaction() as conn:
            for identifier in self._interrupted:
                self._recover_sending(conn, identifier)
        self._interrupted.clear()

    def _reap_media(self):
        task, identifier = self.media_task, self._media_row_id
        if task is None or not task.done():
            return
        self.media_task = self._media_row_id = None
        # result() consumes the completed child's failure, never caller cancellation.
        try:
            task.result()
        except (Exception, asyncio.CancelledError) as exc:
            if identifier is not None:
                self._interrupted.add(identifier)
            logging.getLogger(__name__).warning("Media dispatch interrupted (%s)", type(exc).__name__)

    async def tick(self):
        self._reap_media()
        self._repair_receipts()
        now = time.time()
        with closing(self.db.connect()) as conn:
            due = conn.execute(
                "SELECT 1 FROM outbox WHERE status='pending' AND (expires_at<=? OR next_attempt<=?) LIMIT 1",
                (now, now),
            ).fetchone()
        if due is None:
            return "media_uploading" if self.media_task else "ok"
        # Merged forwards also upload QQ resources. Keep them behind active media.
        condition = (" AND message_format='text' AND NOT (target_kind='group' AND dedupe_key LIKE 'steam:%')"
                     if self.media_task else "")
        with self.db.transaction() as conn:
            self._expire(conn, now)
            has_sendable = conn.execute(
                "SELECT 1 FROM outbox WHERE status='pending' AND next_attempt<=?" + condition + " LIMIT 1",
                (now,),
            ).fetchone()
        if has_sendable is None:
            return "media_uploading" if self.media_task else "ok"
        if not await self.client.ready():
            return "waiting_for_qq_login"
        now = time.time()
        with self.db.transaction() as conn:
            self._expire(conn, now)
            row = conn.execute("SELECT * FROM outbox WHERE status='pending' AND next_attempt<=?" + condition +
                               " ORDER BY CASE WHEN dedupe_key LIKE 'ddl:%' OR (dedupe_key LIKE 'personal:%:brief' "
                               "AND EXISTS (SELECT 1 FROM personal_packages p WHERE p.token=outbox.body AND p.kind IN ('ddl','briefing','urgent'))) "
                               "THEN 0 ELSE 1 END,id LIMIT 1", (now,)).fetchone()
            if not row:
                return "media_uploading" if self.media_task else "ok"
            if row["dedupe_key"].startswith("personal:"):
                from .goal_delivery import defer

                if defer(conn, self.settings, row, now):
                    return "ok"
            if not self.permitted(row):
                conn.execute("UPDATE outbox SET status='cancelled' WHERE id=?", (row["id"],))
                return "ok"
            staging = (row["dedupe_key"].startswith("bili:") and row["message_format"] in {"video", "file"}
                       and getattr(self.settings, "qq_protocol_backend", "napcat") == "neronet")
            conn.execute("UPDATE outbox SET status='sending',attempts=attempts+1,last_error=? WHERE id=?",
                         (BILI_STAGING if staging else None, row["id"]))
        if row["message_format"] in MEDIA_FORMATS or (
            row["message_format"] == "forward" and row["dedupe_key"].startswith(("aidaily:", "personal:"))
        ):
            self._media_row_id = row["id"]
            self.media_task = asyncio.create_task(self._send(dict(row)))
            return "media_uploading"
        try:
            await self._send(dict(row))
        except (Exception, asyncio.CancelledError):
            self._interrupted.add(row["id"])
            raise
        return "ok"

    async def _reserve_send(self):
        async with self.rate_lock:
            delay = self.next_send - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            self.next_send = time.monotonic() + getattr(self.settings, "notification_interval", 0)

    def _check_bili_destination(self, jobs, row, *, final=False):
        with self.db.transaction() as conn:
            job = jobs.delivery_job(row, conn)
            if (job["delivery_status"] != "sending" or job["delivery_error"] != BILI_STAGING
                    or not self.permitted(row)):
                raise BiliError("cancelled")
            current = conn.execute("SELECT expires_at FROM outbox WHERE id=?", (row["id"],)).fetchone()
            if current["expires_at"] is not None and current["expires_at"] <= time.time():
                raise BiliError("expired")
            if final:
                # Serialize the last permission check with cancellation and crash recovery.
                conn.execute("UPDATE outbox SET last_error=NULL WHERE id=?", (row["id"],))

    def _check_pixiv_destination(self, row):
        # The NeroNet transport stages bytes before sending and may emit multiple
        # requests. Recheck permissions and expiry just before each real send.
        with self.db.transaction() as conn:
            current = conn.execute("SELECT status,expires_at FROM outbox WHERE id=?", (row["id"],)).fetchone()
            if current is None or current["status"] != "sending" or not self.permitted(row):
                raise PixivError("cancelled")
            if current["expires_at"] is not None and current["expires_at"] <= time.time():
                raise PixivError("expired")

    def _hust_temporary_groups(self, row):
        with self.db.transaction() as conn:
            current = conn.execute("SELECT status,expires_at FROM outbox WHERE id=?", (row["id"],)).fetchone()
        if (current is None or current["status"] != "sending"
                or (current["expires_at"] is not None and current["expires_at"] <= time.time())
                or not self.hustrun.notification_allowed(row)):
            return ()
        groups = self.db.get_state("access", "groups", self.settings.group_ids)
        if not isinstance(groups, (list, tuple)):
            return ()
        return tuple(g for g in groups if type(g) is int and g > 0 and not self.blacklist.blocked(g, row["target_id"]))

    async def _send(self, row):
        relay_attempted = False
        caption = None
        pixiv_error = None
        pixiv_job_id = None
        pixiv_delivery = False
        try:
            prepared = None
            feature = row["dedupe_key"].split(":", 1)[0]
            cs_delivery = feature == "cs" and row["message_format"] == "image_forward"
            pixiv_delivery = feature == "pixiv" and row["message_format"] in {"image", "image_forward", "file"}
            gemini_image = feature == 'geminimail' and row['message_format'] == 'image'
            poster = row['dedupe_key'].startswith('cs:top20:') and row['message_format']=='image'
            if feature == "relay":
                from .relay_delivery import prepare
                prepared = await asyncio.to_thread(prepare, self.settings, self.db, self.relay_cache, row)
            elif feature == "quiz":
                from packages.core.quiz_cards import prepare
                prepared = await asyncio.to_thread(prepare, row)
            elif poster:
                from packages.core.top20_posters import asset
                prepared = asset(self.cs_results.top20,row)
                if not prepared:
                    raise ValueError('Unavailable poster')
            elif gemini_image:
                from contextlib import closing
                payload = json.loads(row['body'])
                with closing(self.db.connect()) as conn:
                    asset = conn.execute('SELECT image FROM gemini_mail_assets WHERE owner=? AND id=?',(self.settings.owner_qq,payload['asset'])).fetchone()
                    message = conn.execute('SELECT images FROM gemini_mail_messages WHERE owner=? AND id=?',(self.settings.owner_qq,payload['message'])).fetchone()
                if not asset or not message or payload['asset'] not in json.loads(message['images']):
                    raise ValueError('Invalid Gemini mail image')
                prepared = asset['image']
            elif pixiv_delivery:
                try:
                    pixiv_job_id = json.loads(row["body"])["job_id"]
                except (ValueError, TypeError, KeyError):
                    raise ValueError("Invalid notification payload") from None
                if not isinstance(pixiv_job_id, int) or isinstance(pixiv_job_id, bool) or pixiv_job_id <= 0:
                    raise ValueError("Invalid notification payload")
                prepared = await self.pixiv_client.prepare(row["id"])
            elif cs_delivery and self.cs_results is not None:
                report = self.cs_results.report_for_delivery(row)
                prepared = await original_cs_package(report, self.settings.timezone,
                                                     self.cs_results.source.scoreboard_html,
                                                     self.cs_results.source.scoreboard_asset)
            elif row["message_format"] in {"image", "image_forward"}:
                raise ValueError("Image delivery requires a scoped report or download job")
            await self._reserve_send()
            with self.db.transaction() as conn:
                current = conn.execute("SELECT * FROM outbox WHERE id=?", (row["id"],)).fetchone()
                if not current or current["status"] != "sending":
                    return
                if feature in ("quiz", "relay") and any(
                    current[k] != row[k] for k in ("dedupe_key", "body", "target_kind", "target_id", "message_format")
                ):
                    conn.execute("UPDATE outbox SET status='cancelled' WHERE id=?", (row["id"],))
                    return
                if current["expires_at"] is not None and current["expires_at"] <= time.time():
                    conn.execute("UPDATE outbox SET status='expired' WHERE id=?", (row["id"],))
                    if feature=="personal" and row["dedupe_key"].endswith(":brief"):
                        from packages.core.personal_briefing import recover_reminders
                        recover_reminders(self.settings,self.db,conn,row)
                    return
                if feature == "personal":
                    from .goal_delivery import defer

                    if defer(conn, self.settings, row, time.time(), claimed=True):
                        return
                if not self.permitted(row):
                    conn.execute("UPDATE outbox SET status='cancelled' WHERE id=?", (row["id"],))
                    return
                if feature == "relay":
                    from .relay_delivery import defer_recovery
                    now = time.time()
                    if defer_recovery(conn, self.settings, row, now):
                        return
                    conn.execute("UPDATE relay_deliveries SET attempted=? WHERE id=?", (now, row["body"]))
            if feature == "relay":
                relay_attempted = True
                action, params = prepared
                receipt = await self.client._media_call(action, params, timeout=60)
            elif feature == "personal":
                message_id = await personal_delivery.transmit(self.settings, self.db, self.client, row)
                if message_id is None:
                    with self.db.transaction() as conn:
                        conn.execute("UPDATE outbox SET status='cancelled' WHERE id=? AND status='sending'", (row["id"],))
                    return
            elif feature == "quiz":
                # Use the same strict acknowledgement path for text and image announcements.
                receipt = await self.client._media_call(
                    "send_group_msg", {"group_id": row["target_id"], "message": prepared}, timeout=60)
            elif poster:
                import base64
                raw,poster_text = prepared
                segments = [{'type':'image','data':{'file':'base64://'+base64.b64encode(raw).decode()}}]
                if poster_text:
                    segments.append({'type':'text','data':{'text':'\n'+poster_text}})
                receipt = await self.client._media_call('send_group_msg',{'group_id':row['target_id'],'message':segments},timeout=60)
            elif gemini_image:
                import base64
                receipt = await self.client._media_call('send_private_msg', {'user_id':self.settings.owner_qq,'message':[{'type':'image','data':{'file':'base64://'+base64.b64encode(prepared).decode()}}]}, timeout=60)
            elif feature == ai_daily_delivery.FEATURE:
                if row["message_format"] == "forward":
                    payload = json.loads(row["body"])
                    receipt = await self.client.send_forward(
                        "private", row["target_id"], payload["title"], payload["nodes"],
                        name="Kurisu · AI 日报", require_receipt=True)
                else:
                    receipt = await self.client.send("private", row["target_id"], row["body"])
            elif feature == "bili" and row["message_format"] in {"video", "file"}:
                jobs = BiliJobs(self.settings, self.db)
                url, name, caption, size, checksum = jobs.prepare_media(row)
                options = {}
                if getattr(self.settings, "qq_protocol_backend", "napcat") == "neronet":
                    options = dict(expected_size=size, expected_sha256=checksum,
                                   check_staging=lambda: self._check_bili_destination(jobs, row),
                                   before_send=lambda: self._check_bili_destination(jobs, row, final=True))
                receipt = await self.client.send_media(
                    row["target_kind"], row["target_id"], url, name,
                    as_file=row["message_format"] == "file", **options)
            elif cs_delivery:
                receipt = await self.client.send_cs_result(row["target_id"], *prepared)
            elif pixiv_delivery:
                delivery_options = {}
                if getattr(self.settings, "qq_protocol_backend", "napcat") == "neronet":
                    delivery_options["before_send"] = lambda: self._check_pixiv_destination(row)
                if row["message_format"] == "file":
                    receipt = await self.client.send_media(
                        row["target_kind"], row["target_id"], prepared["file"]["url"], prepared["file"]["name"],
                        as_file=True, provider="pixiv", **delivery_options)
                else:
                    receipt = await self.client.send_images(
                        row["target_kind"], row["target_id"], prepared["images"], prepared["caption"],
                        forward=row["message_format"] == "image_forward", **delivery_options)
                if row["message_format"] in {"image", "file"}:
                    caption = prepared["caption"]
            elif row["message_format"] in {"video", "file"}:
                raise ValueError("Media delivery requires a scoped download job")
            elif row["message_format"] == "forward":
                payload = json.loads(row["body"])
                if not isinstance(payload, dict):
                    raise ValueError("Invalid forward payload")
                title, nodes = payload.get("title"), payload.get("nodes")
                if feature == "steam":
                    if row["target_kind"] != "group":
                        raise ValueError("Forward payload requires an authorized Steam group")
                    receipt = await self.client.send_group_forward(row["target_id"], title, nodes)
                elif feature == "pixiv":
                    if isinstance(nodes, list) and len(nodes) == 1 and isinstance(nodes[0], str):
                        nodes = [_notice_text(row["dedupe_key"], nodes[0])]
                    receipt = await self.client.send_forward(row["target_kind"], row["target_id"], title, nodes)
                else:
                    raise ValueError("Forward payload requires an authorized notification")
            elif feature == "steam" and row["target_kind"] == "group":
                receipt = await self.client.send_group_forward(row["target_id"], "Steam 国区播报", [row["body"]])
            else:
                options = {}
                if (feature == "hustrun" and row["target_kind"] == "private" and row["message_format"] == "text"
                        and getattr(self.settings, "qq_protocol_backend", "napcat") == "neronet"):
                    options["temporary_groups"] = lambda: self._hust_temporary_groups(row)
                receipt = await self.client.send(
                    row["target_kind"], row["target_id"], _notice_text(row["dedupe_key"], row["body"]), **options)
            if feature != "personal":
                # Personal delivery validates each part itself and returns an
                # opaque digest for files. Other sends return OneBot data.
                message_id = require_receipt(receipt, "file_id" if row["message_format"] == "file" else "message_id")
        except asyncio.CancelledError:
            with self.db.transaction() as conn:
                self._recover_sending(conn, row["id"])
            raise
        except SendUncertain as exc:
            error = "qq_media_transfer_failed" if exc.reason == "qq_media_transfer_failed" else "acknowledgement_missing"
            status, next_attempt = "uncertain", 0
        except SendRejected as exc:
            attempts = row["attempts"] + 1
            if feature == "personal" and row["message_format"] == "forward":
                with self.db.transaction() as conn:
                    pkg = personal_delivery.lookup(conn, self.settings, row)
                    if pkg and pkg["link"] and conn.execute(
                        "UPDATE outbox SET status='failed',last_error='forward_rejected' WHERE id=? AND status='sending'",
                        (row["id"],)
                    ).rowcount:
                        personal_delivery.fallback(self.db, conn, row)
                        return
            status = "failed" if attempts >= 3 else "pending"
            error = "temp_session_unavailable" if isinstance(exc, TempSessionUnavailable) else "onebot_rejected"
            next_attempt = time.time() + 30 * 2 ** attempts
        except BiliError as exc:
            status = exc.code if exc.code in {"cancelled", "expired"} else "failed"
            error, next_attempt = "bili_" + exc.code, 0
        except PixivError as exc:
            pixiv_error = exc.code
            attempts = row["attempts"] + 1
            retry = exc.code == "auth" or exc.code == "network" and attempts < 3
            status = "pending" if retry else "cancelled" if exc.code == "cancelled" else "expired" if exc.code == "expired" else "failed"
            error, next_attempt = "pixiv_" + exc.code, time.time() + 30 * 2 ** min(attempts, 3)
            PixivJobs(self.settings, self.db)
        except (ValueError, TypeError, KeyError, OSError):
            if relay_attempted:
                status, error, next_attempt = "uncertain", "send_result_unknown", 0
            else:
                status, error, next_attempt = "failed", "invalid_notification_payload", 0
        except Exception:
            status, error, next_attempt = "uncertain", "send_result_unknown", 0
        else:
            status, error, next_attempt = "sent", None, 0
        with self.db.transaction() as conn:
            updated = conn.execute("UPDATE outbox SET status=?,last_error=?,next_attempt=? WHERE id=? AND status='sending'",
                                   (status, error, next_attempt, row["id"]))
            if status == "sent" and updated.rowcount and feature == "relay":
                conn.execute("UPDATE relay_deliveries SET receipt=? WHERE id=?", (str(message_id), row["body"]))
            if status == "sent" and updated.rowcount and feature == "quiz":
                from packages.core.quiz import acknowledge
                acknowledge(conn, row, message_id)
            if updated.rowcount and feature == "personal":
                if status == "sent":
                    personal_delivery.acknowledged(self.db,conn,row,message_id)
                elif status == "failed" and row["dedupe_key"].endswith(":brief"):
                    from packages.core.personal_briefing import recover_reminders
                    recover_reminders(self.settings,self.db,conn,row)
            if status == "sent" and updated.rowcount and feature == ai_daily_delivery.FEATURE:
                ai_daily_delivery.acknowledged(self.settings, self.db, conn, row, message_id)
            if status == "sent" and updated.rowcount and caption:
                if pixiv_delivery:
                    self.db.enqueue(row["dedupe_key"] + ":caption", row["target_kind"], row["target_id"],
                                    status_payload(pixiv_job_id, caption), row["expires_at"], conn,
                                    message_format="forward")
                else:
                    self.db.enqueue(row["dedupe_key"] + ":caption", row["target_kind"], row["target_id"], caption,
                                    row["expires_at"], conn)
            if status == "sent" and pixiv_delivery:
                conn.execute("UPDATE pixiv_jobs SET error_code='' WHERE delivery_key=?", (row["dedupe_key"],))
            if status == "uncertain" and pixiv_delivery and updated.rowcount and error == "qq_media_transfer_failed":
                conn.execute("UPDATE pixiv_jobs SET error_code='qq_media' WHERE delivery_key=?", (row["dedupe_key"],))
            if status == "uncertain" and pixiv_delivery and updated.rowcount and self.permitted(row):
                key = f"pixiv:{pixiv_job_id}:delivery-status"
                prior = conn.execute(
                    "SELECT 1 FROM outbox WHERE target_kind=? AND target_id=? "
                    "AND (dedupe_key=? OR dedupe_key LIKE ?) AND status IN ('pending','sending','sent','uncertain') LIMIT 1",
                    (row["target_kind"], row["target_id"], key, f"pixiv:{pixiv_job_id}:result:%:delivery-status"),
                ).fetchone()
                if not prior:
                    reason = "QQ返回媒体传输失败" if error == "qq_media_transfer_failed" else "QQ发送未取得成功回执"
                    text = f"Pixiv 任务 #{pixiv_job_id} 已缓存，{reason}。可用 #pixiv 状态 {pixiv_job_id} 查看。"
                    if row["message_format"] in {"image", "image_forward"}:
                        text += f"普通单页插画未收到时，可发送 #pixiv 重发 {pixiv_job_id} 文件，改用原图附件。"
                    self.db.enqueue(key, row["target_kind"], row["target_id"], status_payload(pixiv_job_id, text),
                                    row["expires_at"], conn, message_format="forward")
            if pixiv_error:
                conn.execute("UPDATE pixiv_jobs SET error_code=? WHERE delivery_key=?", (pixiv_error, row["dedupe_key"]))
                if pixiv_error == "auth":
                    conn.execute("UPDATE outbox SET attempts=MAX(0,attempts-1) WHERE id=?", (row["id"],))
                if status == "failed" and self.permitted(row):
                    text = f"Pixiv 图片交付结束。{PixivError(pixiv_error)}"
                    self.db.enqueue(row["dedupe_key"] + ":error", row["target_kind"], row["target_id"],
                                    status_payload(pixiv_job_id, text), row["expires_at"], conn,
                                    message_format="forward")

    async def close(self):
        if self.media_task:
            self.media_task.cancel()
            await asyncio.gather(self.media_task, return_exceptions=True)
        self._reap_media()
        try:
            self._repair_receipts()
        except Exception as exc:
            # Startup also reconciles sending rows, even after a hard shutdown.
            logging.getLogger(__name__).warning("Receipt recovery deferred (%s)", type(exc).__name__)
        close_client = getattr(self.client, "close", None)
        if callable(close_client):
            await close_client()
