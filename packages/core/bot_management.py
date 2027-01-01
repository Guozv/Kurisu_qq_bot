"""QQ administration ledger. Store typed changes only, never the instruction or a chat reply."""

from __future__ import annotations

from contextlib import closing
import hashlib
import json
import secrets
import time

from .admin_management import ManagementStore
from .profile_memory import ProfileError, packed

SCHEMA = """
CREATE TABLE IF NOT EXISTS bot_admin_turns(
 id TEXT PRIMARY KEY, bot INTEGER, owner INTEGER, origin INTEGER NOT NULL, audience INTEGER NOT NULL,
 created REAL NOT NULL, expires REAL NOT NULL, phase TEXT NOT NULL, actions TEXT NOT NULL,
 snapshot TEXT NOT NULL, receipt TEXT, receipt_ref TEXT NOT NULL,
 UNIQUE(bot,owner,receipt_ref));
CREATE INDEX IF NOT EXISTS bot_admin_lookup ON bot_admin_turns(bot,owner,audience,phase,created);
CREATE TABLE IF NOT EXISTS bot_admin_access_epoch(bot INTEGER PRIMARY KEY, rev INTEGER NOT NULL);
CREATE TRIGGER IF NOT EXISTS bot_admin_access_insert AFTER INSERT ON state
 WHEN NEW.namespace='access' AND NEW.key='groups'
 BEGIN UPDATE bot_admin_access_epoch SET rev=rev+1; END;
CREATE TRIGGER IF NOT EXISTS bot_admin_access_update AFTER UPDATE ON state
 WHEN NEW.namespace='access' AND NEW.key='groups'
 BEGIN UPDATE bot_admin_access_epoch SET rev=rev+1; END;
CREATE TRIGGER IF NOT EXISTS bot_admin_access_delete AFTER DELETE ON state
 WHEN OLD.namespace='access' AND OLD.key='groups'
 BEGIN UPDATE bot_admin_access_epoch SET rev=rev+1; END;
"""
WINDOW = 300
RECENT = 600
RETENTION = 30 * 86400


def digest(x):
    return hashlib.sha256(packed(x).encode()).hexdigest()


def turn_key(req):
    return digest([req.bot_id, req.user_id, req.kind, req.target_id, str(req.message_id)])


def scope(req):
    return req.target_id if req.kind == "group" else 0


def install(app):
    app.db.execute_script(SCHEMA)
    with app.db.transaction() as c:
        c.execute("INSERT OR IGNORE INTO bot_admin_access_epoch VALUES (?,0)", (app.settings.bot_qq,))
    ManagementStore(app.settings, app.db)


def epoch(app):
    with closing(app.db.connect()) as c:
        return c.execute(
            "SELECT rev FROM bot_admin_access_epoch WHERE bot=?", (app.settings.bot_qq,)
        ).fetchone()[0]


def allowed(app, req):
    s = app.settings
    return bool(
        s.owner_qq
        and s.bot_qq
        and s.owner_qq != s.bot_qq
        and req.user_id == s.owner_qq
        and req.bot_id == s.bot_qq
        and app._permitted(req)
        and (
            req.kind == "private"
            and req.target_id == s.owner_qq
            or req.kind == "group"
            and req.addressed
            and req.explicit_at is True
        )
        and app.db.get_state("features", "bot_management", True)
        and getattr(app, "personal", None)
        and getattr(app.personal, "enabled", lambda: False)()
    )


def _purge(c, now):
    c.execute("DELETE FROM bot_admin_turns WHERE created<?", (now - RETENTION,))
    c.execute(
        """UPDATE bot_admin_turns SET actions='[]',snapshot='',receipt=NULL,
                 phase=CASE WHEN phase IN ('pending','preview') THEN 'expired' ELSE phase END
                 WHERE expires<=? AND phase!='running' AND actions!='[]'""",
        (now,),
    )
    c.execute(
        """UPDATE bot_admin_turns SET phase='uncertain',actions='[]',snapshot=''
                 WHERE created<? AND phase='running'""",
        (now - 600,),
    )


def new(app, req, actions, snapshot, *, preview=False, window=WINDOW, delegated=False):
    """Atomically claim an inbound turn before any writes, transfer or delivery."""
    key = secrets.token_hex(6)
    now = time.time()
    with app.db.transaction() as c:
        _purge(c, now)
        changed = c.execute(
            """INSERT OR IGNORE INTO bot_admin_turns
               VALUES(?,?,?,?,?,?,?,?,?,?,NULL,?)""",
            (
                key,
                req.bot_id,
                req.user_id,
                scope(req),
                0 if preview else scope(req),
                now,
                now + (window if preview else RECENT),
                "delegated" if delegated else "preview" if preview else "running",
                packed(actions),
                snapshot,
                turn_key(req),
            ),
        )
        if not changed.rowcount:
            raise ProfileError("这条消息已处理，未重复执行。")
    return key


def reserve_tool(app, req):
    """Fence an owner message across tools, including a restart before the QQ receipt.

    A delegated call owns its own audit and undo record. No profile/quiz data
    or uncertain operation is ever replayed by the admin confirmation path.
    """
    return new(app, req, [], "", delegated=True)


def seen(app, req):
    with closing(app.db.connect()) as c:
        return (
            c.execute(
                "SELECT 1 FROM bot_admin_turns WHERE bot=? AND owner=? AND receipt_ref=?",
                (req.bot_id, req.user_id, turn_key(req)),
            ).fetchone()
            is not None
        )


def delivered(app, key, receipt):
    if key and receipt:
        with app.db.transaction() as c:
            c.execute(
                """UPDATE bot_admin_turns SET phase='pending',receipt=? WHERE id=? AND bot=? AND owner=?
                   AND phase='preview' AND expires>?""",
                (str(receipt), key, app.settings.bot_qq, app.settings.owner_qq, time.time()),
            )


def get_pending(app, req, code):
    if req.kind != "private" or not (code or req.reply_message_id):
        raise ProfileError("请在主人私聊中引用操作预览并回复「确认管理」，或附上预览中的编号。")
    with closing(app.db.connect()) as c:
        rows = c.execute(
            """SELECT * FROM bot_admin_turns WHERE bot=? AND owner=? AND audience=0
               AND phase='pending' AND receipt IS NOT NULL AND expires>?
               AND (?='' OR id=?) AND (?='' OR receipt=?)""",
            (
                req.bot_id,
                req.user_id,
                time.time(),
                code,
                code,
                str(req.reply_message_id or ""),
                str(req.reply_message_id or ""),
            ),
        ).fetchall()
    if len(rows) != 1:
        raise ProfileError("未找到相符的有效预览，可能已处理、未送达或已过期。")
    return dict(rows[0])


def claim(app, req, row, cancel):
    with app.db.transaction() as c:
        if not c.execute(
            """UPDATE bot_admin_turns SET phase=? WHERE id=? AND bot=? AND owner=? AND phase='pending'
               AND expires>? AND receipt=?""",
            (
                "cancelled" if cancel else "running",
                row["id"],
                req.bot_id,
                req.user_id,
                time.time(),
                row["receipt"],
            ),
        ).rowcount:
            raise ProfileError("预览状态已变化，未重复执行。")
        if not c.execute(
            "INSERT OR IGNORE INTO bot_admin_turns VALUES(?,?,?,0,0,?,?,?,'[]','',NULL,?)",
            (
                secrets.token_hex(6),
                req.bot_id,
                req.user_id,
                time.time(),
                time.time(),
                "confirmation",
                turn_key(req),
            ),
        ).rowcount:
            raise ProfileError("确认消息已使用。")


def finish(app, key, status, actions, snapshot="", undo=None):
    """Keep audit metadata in the same feed as web actions. No raw parameters or returned prose."""
    now = time.time()
    s = app.settings
    with app.db.transaction() as c:
        c.execute(
            """UPDATE bot_admin_turns SET phase=?, actions=?, snapshot=?, expires=?
               WHERE id=? AND bot=? AND owner=?""",
            (status, packed(undo or []), snapshot, now + RECENT, key, s.bot_qq, s.owner_qq),
        )
        ident = "qq-manage-" + key
        labels = list(dict.fromkeys(a["action"] for a in actions))
        msg = "主人 QQ 管理 · " + "、".join(labels) + f" · {len(actions)} 项"
        c.execute(
            """INSERT OR IGNORE INTO admin_jobs
               (bot,id,owner,action,params,fingerprint,state,created_at,started_at,finished_at,result)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                s.bot_qq,
                ident,
                s.owner_qq,
                labels[0] if len(labels) == 1 else "bot.batch",
                "{}",
                digest([key, labels]),
                status,
                now,
                now,
                now,
                msg,
            ),
        )


def latest_undo(app, req):
    with closing(app.db.connect()) as c:
        row = c.execute(
            """SELECT * FROM bot_admin_turns WHERE bot=? AND owner=? AND origin=? AND audience=?
               AND phase IN ('done','failed','uncertain','running','reverted') ORDER BY created DESC LIMIT 1""",
            (req.bot_id, req.user_id, scope(req), scope(req)),
        ).fetchone()
    if row and row["phase"] == "done" and row["expires"] > time.time() and json.loads(row["actions"]):
        return dict(row)
    raise ProfileError("当前会话最近一次操作不支持撤销，或已超过十分钟。")


def remember(app, req, gid):
    if not gid or req.kind != "private":
        return
    app.db.set_state(
        "bot_admin_context",
        f"{req.bot_id}:{req.user_id}",
        {"gid": gid, "until": time.time() + RECENT, "epoch": epoch(app)},
    )


def recent(app, req):
    value = app.db.get_state("bot_admin_context", f"{req.bot_id}:{req.user_id}", {})
    if (
        value.get("until", 0) > time.time()
        and value.get("epoch") == epoch(app)
        and value.get("gid") in app.groups
    ):
        return value["gid"]
