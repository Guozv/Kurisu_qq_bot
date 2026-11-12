"""Independent personal web passwords; no campus credentials or QQ transport."""
import json
import secrets

from packages.core.hustrun import HustError, digest
from packages.core.passwords import password_hash, verify_password

SESSION_SECONDS = 12 * 3600
SETUP_SECONDS = 24 * 3600
LOGIN_MESSAGE = "QQ号或网页密码不正确，或暂时无法登录，请稍后重试。"
DUMMY_HASH = password_hash(secrets.token_urlsafe(24))


class WebAuthError(HustError):
    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code, self.status = code, status


def qq_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise WebAuthError("invalid_qq", "请填写有效的QQ号。")
    text = str(value).strip()
    if not text.isascii() or not text.isdigit() or not 0 < int(text) <= 9223372036854775807:
        raise WebAuthError("invalid_qq", "请填写有效的QQ号。")
    return int(text)


def check_password(value):
    if (not isinstance(value, str) or not 12 <= len(value) <= 128 or value.isspace()
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise WebAuthError("password_format", "网页密码需为12–128个字符，可使用密码管理器。")


class SportsWebAuth:
    def __init__(self, store):
        self.store, self.db, self.bot = store, store.db, store.bot

    def credential(self, qq, c):
        row = c.execute("SELECT * FROM hust_web_credentials WHERE bot=? AND qq=?", (self.bot, qq)).fetchone()
        return dict(row) if row else None

    def _invalidate(self, qq, c):
        c.execute("DELETE FROM hust_caps WHERE bot=? AND qq=? AND kind IN ('session','web','web_setup','web_confirm')", (self.bot, qq))

    def users(self):
        with self.db.transaction() as c:
            rows = c.execute("SELECT u.qq,u.label,u.active,u.revision,c.revision AS password_revision,c.password_hash,c.locked "
                             "FROM hust_users u LEFT JOIN hust_web_credentials c ON c.bot=u.bot AND c.qq=u.qq WHERE u.bot=? ORDER BY u.qq", (self.bot,)).fetchall()
        return [{"qq": row["qq"], "label": row["label"], "active": bool(row["active"]),
                 "has_password": bool(row["password_hash"] and not row["locked"] and row["password_revision"] == row["revision"]),
                 "is_owner": row["qq"] == self.store.s.owner_qq} for row in rows]

    def setup_link(self, qq, label="", *, reset=False):
        qq = qq_number(qq)
        if not isinstance(label, str) or len(label) > 40:
            raise WebAuthError("invalid_label", "备注最多40个字符。")
        with self.db.transaction() as c:
            user = self.store.user(qq, c)
            credential = self.credential(qq, c)
            if reset and not user:
                raise WebAuthError("not_authorized", "该QQ尚未获得授权。")
            if user and credential and credential["revision"] == user["revision"] and credential["password_hash"] and not credential["locked"] and not reset:
                raise WebAuthError("password_exists", "已设置网页密码，请使用重置密码功能。", 409)
            if not user:
                c.execute("INSERT INTO hust_users(bot,qq,label) VALUES(?,?,?) ON CONFLICT(bot,qq) DO UPDATE SET "
                          "active=1,revision=revision+1,account=NULL,masked='',name='',configured=0,auto=0,token_exp=0,label=excluded.label", (self.bot, qq, label))
                user = self.store.user(qq, c)
            elif label:
                c.execute("UPDATE hust_users SET label=? WHERE bot=? AND qq=?", (label, self.bot, qq))
            version = (credential["version"] if credential else 0) + 1
            c.execute("INSERT INTO hust_web_credentials(bot,qq,revision,version,locked) VALUES(?,?,?,?,1) "
                      "ON CONFLICT(bot,qq) DO UPDATE SET revision=excluded.revision,version=excluded.version,locked=1", (self.bot, qq, user["revision"], version))
            self._invalidate(qq, c)
            token = self.store.capability("web_setup", qq, {"web_version": version, "purpose": "reset" if reset else "setup"}, SETUP_SECONDS, c)
        return {"qq": qq, "url": self.store.s.hustrun_public_url.rstrip("/") + "/sports/#setup=" + token,
                "expires_at": self.store.clock() + SETUP_SECONDS}

    def setup_info(self, token):
        with self.db.transaction() as c:
            row = self.store.consume(token, "web_setup", c, delete=False)
            credential = self.credential(row["qq"], c)
            if not credential or not credential["locked"] or credential["version"] != json.loads(row["payload"])["web_version"]:
                raise WebAuthError("setup_expired", "设置链接无效或已过期，请联系管理员重新生成。")
            return {"qq": row["qq"], "purpose": json.loads(row["payload"])["purpose"]}

    def _new_session(self, qq, version, c):
        token = self.store.capability("session", qq, {"csrf": secrets.token_urlsafe(24), "web_version": version}, SESSION_SECONDS, c)
        c.execute("DELETE FROM hust_caps WHERE bot=? AND qq=? AND kind='session' AND hash NOT IN "
                  "(SELECT hash FROM hust_caps WHERE bot=? AND qq=? AND kind='session' ORDER BY expires DESC,rowid DESC LIMIT 8)", (self.bot, qq, self.bot, qq))
        return token

    def setup_password(self, token, password):
        check_password(password)
        encoded = password_hash(password)
        with self.db.transaction() as c:
            row = self.store.consume(token, "web_setup", c)
            credential = self.credential(row["qq"], c)
            if not credential or not credential["locked"] or credential["version"] != json.loads(row["payload"])["web_version"]:
                raise WebAuthError("setup_expired", "设置链接无效或已过期。")
            version = credential["version"] + 1
            c.execute("UPDATE hust_web_credentials SET password_hash=?,version=?,locked=0 WHERE bot=? AND qq=?", (encoded, version, self.bot, row["qq"]))
            self._invalidate(row["qq"], c)
            c.execute("DELETE FROM hust_web_failures WHERE bot=? AND qq=?", (self.bot, row["qq"]))
            return self._new_session(row["qq"], version, c)

    def login(self, qq, password):
        try:
            qq = qq_number(qq)
        except WebAuthError:
            raise WebAuthError("invalid_credentials", LOGIN_MESSAGE, 401) from None
        now = self.store.clock()
        with self.db.transaction() as c:
            user, credential = self.store.user(qq, c), self.credential(qq, c)
            failure = c.execute("SELECT * FROM hust_web_failures WHERE bot=? AND qq=?", (self.bot, qq)).fetchone()
        valid = bool(user and credential and not credential["locked"] and credential["revision"] == user["revision"] and credential["password_hash"])
        encoded = credential["password_hash"] if valid else DUMMY_HASH
        password_ok = isinstance(password, str) and 1 <= len(password) <= 128 and verify_password(password, encoded)
        if failure and failure["locked_until"] > now:
            raise WebAuthError("invalid_credentials", LOGIN_MESSAGE, 401)
        if not valid or not password_ok:
            with self.db.transaction() as c:
                f = c.execute("SELECT * FROM hust_web_failures WHERE bot=? AND qq=?", (self.bot, qq)).fetchone()
                count = (f["failures"] if f and now - f["updated"] < 900 and f["locked_until"] <= now and f["failures"] < 5 else 0) + 1
                until = now + 900 if count >= 5 else 0
                c.execute("INSERT INTO hust_web_failures VALUES(?,?,?,?,?) ON CONFLICT(bot,qq) DO UPDATE SET failures=excluded.failures,locked_until=excluded.locked_until,updated=excluded.updated", (self.bot, qq, count, until, now))
                c.execute("DELETE FROM hust_web_failures WHERE updated<?", (now - 86400,))
            raise WebAuthError("invalid_credentials", LOGIN_MESSAGE, 401)
        with self.db.transaction() as c:
            fresh = self.credential(qq, c)
            current = self.store.user(qq, c)
            if not current or not fresh or fresh["locked"] or fresh["version"] != credential["version"] or current["revision"] != credential["revision"]:
                raise WebAuthError("invalid_credentials", LOGIN_MESSAGE, 401)
            c.execute("DELETE FROM hust_web_failures WHERE bot=? AND qq=?", (self.bot, qq))
            return self._new_session(qq, fresh["version"], c)

    def change_password(self, session, old_password, password):
        check_password(password)
        row = self.store.session(session)
        with self.db.transaction() as c:
            credential = self.credential(row["qq"], c)
        if credential and credential["revision"] == row["revision"] and credential["password_hash"]:
            if not isinstance(old_password, str) or not verify_password(old_password, credential["password_hash"]):
                raise WebAuthError("old_password", "原网页密码不正确。")
        encoded = password_hash(password)
        with self.db.transaction() as c:
            row = self.store.session(session, c)
            current = self.credential(row["qq"], c)
            if current and current["revision"] == row["revision"] and (not credential or current["version"] != credential["version"]):
                raise WebAuthError("password_changed", "网页密码已更新，请重新登录。", 401)
            version = (current["version"] if current else 0) + 1
            c.execute("INSERT INTO hust_web_credentials VALUES(?,?,?,?,?,0) ON CONFLICT(bot,qq) DO UPDATE SET revision=excluded.revision,password_hash=excluded.password_hash,version=excluded.version,locked=0", (self.bot, row["qq"], row["revision"], encoded, version))
            self._invalidate(row["qq"], c)

    def logout(self, token):
        with self.db.transaction() as c:
            c.execute("DELETE FROM hust_caps WHERE hash=? AND bot=? AND kind='session'", (digest(token), self.bot))
