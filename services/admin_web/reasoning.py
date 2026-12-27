"""Per-audience GPT tiering controls. Admin statistics never contain message text."""

from __future__ import annotations

import csv
import hashlib
import json
import math
import re
import time
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path

from fastapi import Depends, HTTPException
from fastapi.responses import JSONResponse

from packages.core.profile_memory import packed, state
from packages.core.reasoning_policy import DEFAULTS, DEPTHS, NS, check, key_for
from packages.core.reasoning_turn import SCHEMA

PATH = "/api/workspace/reasoning/{audience}"
WEEK = 7 * 86400
INTENTS = ("question", "casual", "operation")


def _scope(conn, settings, audience):
    bot = settings.bot_qq
    if audience == "default":
        return key_for(bot, "default", 0)
    if audience == "private":
        return key_for(bot, "private", settings.owner_qq)
    if not re.fullmatch(r"[1-9][0-9]{0,18}", audience):
        raise HTTPException(422, "无效的会话。")
    gid = int(audience)
    if gid not in (state(conn, "access", "groups", settings.group_ids) or []):
        raise HTTPException(403, "该群未获授权。")
    return key_for(bot, "group", gid)


def _settings(conn, settings, scope):
    bot = str(settings.bot_qq)
    base = state(conn, NS, bot, {})
    local = state(conn, NS, scope, {}) if scope != bot else {}
    config = DEFAULTS.copy()
    for override in (base, local):
        config.update({k: v for k, v in override.items() if check(k, v)})
    return config, bool(local)


def _feedback_owner(settings):
    bot, owner = settings.bot_qq, settings.owner_qq
    return bool(bot and owner and bot != owner)


def _feedback_scopes(conn, settings):
    if not _feedback_owner(settings):
        raise HTTPException(403, "请先配置独立的机器人与主人账号。")
    bot = settings.bot_qq
    return {
        key_for(bot, "private", settings.owner_qq): "private",
        **{
            key_for(bot, "group", gid): str(gid)
            for gid in state(conn, "access", "groups", settings.group_ids) or ()
        },
    }


def _preserve_corrections(db, settings):
    """Move legacy corrections exactly once, before expiring the source metrics."""
    if not _feedback_owner(settings):
        return
    with db.transaction() as conn:
        scopes = packed(list(_feedback_scopes(conn, settings)))
        conn.execute(
            """INSERT OR IGNORE INTO gpt_tier_corrections
                   (bot,owner,scope,id,at,automatic,intent,correction,route,effort)
               SELECT bot,?,scope,id,at,automatic,intent,correction,route,effort FROM gpt_tier_turns
               WHERE bot=? AND scope IN (SELECT value FROM json_each(?))
                 AND correction IN ('casual','question','operation') AND correction!=intent""",
            (settings.owner_qq, settings.bot_qq, scopes),
        )
        # An unscoped legacy vote must not be copied to a different owner on a later restart.
        conn.execute(
            """UPDATE gpt_tier_turns SET correction=NULL WHERE bot=?
               AND scope IN (SELECT value FROM json_each(?)) AND correction IS NOT NULL""",
            (settings.bot_qq, scopes),
        )


def _feedback_history(conn, settings, offset):
    scopes = _feedback_scopes(conn, settings)
    args = (settings.bot_qq, settings.owner_qq, packed(list(scopes)))
    visible = (
        "FROM gpt_tier_corrections WHERE bot=? AND owner=? AND scope IN (SELECT value FROM json_each(?)) "
    )
    patterns = [
        dict(row)
        for row in conn.execute(
            "SELECT intent,correction,COUNT(*) AS count "
            + visible
            + "GROUP BY intent,correction ORDER BY count DESC,intent,correction",
            args,
        )
    ]
    recent = []
    for row in conn.execute(
        "SELECT id,at,scope,automatic,intent,correction,route,effort "
        + visible
        + "ORDER BY at DESC,id DESC LIMIT 40 OFFSET ?",
        (*args, offset),
    ):
        item = dict(row)
        item["audience"] = scopes[item.pop("scope")]
        recent.append(item)
    turns = conn.execute(
        """SELECT t.id,t.at,'private' AS audience,t.automatic,t.intent,NULL AS correction,
                  t.route,t.effort,t.completed,t.millis
           FROM gpt_tier_turns t LEFT JOIN gpt_tier_corrections f
             ON f.bot=t.bot AND f.owner=? AND f.scope=t.scope AND f.id=t.id
           WHERE t.bot=? AND t.scope=? AND t.at>=? AND f.id IS NULL
           ORDER BY t.at DESC,t.id DESC LIMIT 10""",
        (settings.owner_qq, settings.bot_qq, _scope(conn, settings, "private"), time.time() - WEEK),
    )
    return dict(
        total=sum(item["count"] for item in patterns),
        patterns=patterns,
        recent=recent,
        recent_turns=[dict(row) for row in turns],
    )


def _stats(conn, settings, scope):
    bot = settings.bot_qq
    is_default = scope == str(bot)
    if is_default:
        scopes = [
            key_for(bot, "group", gid) for gid in state(conn, "access", "groups", settings.group_ids) or ()
        ]
    else:
        scopes = [scope]
    rows = conn.execute(
        """SELECT t.id,t.at,t.automatic,t.intent,t.route,t.effort,t.upgraded,t.completed,t.millis,
                  t.requests,t.attempts,f.correction
           FROM gpt_tier_turns t LEFT JOIN gpt_tier_corrections f
             ON f.bot=t.bot AND f.owner=? AND f.scope=t.scope AND f.id=t.id
           WHERE t.bot=? AND t.scope IN (SELECT value FROM json_each(?)) AND t.at>=?
           ORDER BY t.at DESC,t.id DESC""",
        (settings.owner_qq, bot, packed(scopes), time.time() - WEEK),
    )
    intents = Counter()
    timings = defaultdict(list)
    usage = defaultdict(Counter)
    recent = []
    upgrades = completed = total = logical = attempts = corrections = 0
    for row in rows:
        total += 1
        intents[row["intent"]] += 1
        logical += row["requests"]
        corrections += int(bool(row["correction"]))
        if row["upgraded"]:
            upgrades += 1
            completed += row["completed"]
        if not is_default and len(recent) < 40:
            recent.append(
                {
                    k: row[k]
                    for k in (
                        "id",
                        "at",
                        "intent",
                        "route",
                        "effort",
                        "automatic",
                        "completed",
                        "millis",
                        "correction",
                    )
                }
            )
        for request in json.loads(row["attempts"]):
            attempts += 1
            tier = request["sent"]
            timings[tier].append(request["elapsed_ms"])
            usage[tier]["fallback"] += int(tier != request["requested"])
            usage[tier]["failed"] += int(request["outcome"] != "ok")
            if request["input_tokens"] is not None and request["output_tokens"] is not None:
                usage[tier]["samples"] += 1
                usage[tier]["input"] += request["input_tokens"]
                usage[tier]["output"] += request["output_tokens"]
    levels = []
    for key, ms in sorted(timings.items()):
        ms.sort()
        token = usage[key]
        levels.append(
            dict(
                effort=key,
                count=len(ms),
                average_ms=round(sum(ms) / len(ms)),
                p95_ms=ms[math.ceil(0.95 * len(ms)) - 1],
                samples=token["samples"],
                input=token["input"] if token["samples"] else None,
                output=token["output"] if token["samples"] else None,
                failed=token["failed"],
                fallback=token["fallback"],
            )
        )
    return dict(
        turns=total,
        intents=intents,
        upgrades=upgrades,
        upgraded_ok=completed,
        requests=logical,
        attempts=attempts,
        levels=levels,
        recent=recent,
        corrections=corrections,
    )


_SAMPLES = Path(__file__).resolve().parents[2] / "scripts" / "tiering_samples.tsv"
_REVIEW = "/api/workspace/reasoning/review/"
_REVIEW_NS = "gpt_intent_review"
_REPORT_NS = "gpt_intent_report"


def _blind_set(settings):
    if not settings.bot_qq or not settings.owner_qq or settings.bot_qq == settings.owner_qq:
        raise HTTPException(403, "请先配置独立的机器人与主人账号。")
    # Only project the context columns. The supplied TSV is grouped by its provisional
    # label, so the browser must not receive either its row order or its original IDs.
    try:
        with _SAMPLES.open(encoding="utf8", newline="") as f:
            rows = [
                {k: row[k] for k in ("scope", "context", "text")} for row in csv.DictReader(f, delimiter="\t")
            ]
        if not rows or not all(all(row.values()) for row in rows):
            raise ValueError
    except (OSError, ValueError, KeyError, csv.Error):
        raise HTTPException(503, "意图样本暂时不可用，请检查部署内容。") from None
    version = hashlib.sha256(packed(rows).encode()).hexdigest()
    key = f"{settings.bot_qq}:{settings.owner_qq}:{version}"
    order = sorted(range(len(rows)), key=lambda i: hashlib.sha256(f"{version}:{i}".encode()).digest())
    return version, key, [(str(i + 1), rows[i]) for i in order]


def _review(conn, key):
    return state(conn, _REVIEW_NS, key, {"revision": 0, "choices": {}})


def install(app, settings, db, authenticated):
    db.execute_script(SCHEMA)
    _preserve_corrections(db, settings)
    auth = [Depends(authenticated)]

    @app.get(_REVIEW + "corrections", dependencies=auth)
    def correction_history(offset: int = 0):
        if not 0 <= offset < 2**31:
            raise HTTPException(422, "无效的起始位置。")
        with closing(db.connect()) as conn:
            conn.execute("BEGIN")
            return _feedback_history(conn, settings, offset)

    @app.get(_REVIEW + "items", dependencies=auth)
    def blind_items():
        version, key, items = _blind_set(settings)
        with closing(db.connect()) as conn:
            conn.execute("BEGIN")
            saved = _review(conn, key)
            last = state(conn, _REPORT_NS, key, {})
        return {
            "report": last.get("report") if last.get("revision") == saved["revision"] else None,
            "version": version,
            "revision": saved["revision"],
            "done": len(saved["choices"]),
            "items": [{**row, "choice": saved["choices"].get(i)} for i, row in items],
        }

    @app.post(_REVIEW + "items", dependencies=auth)
    def save_choice(body: dict):
        version, key, items = _blind_set(settings)
        if (
            set(body) != {"version", "revision", "index", "choice"}
            or type(body["index"]) is not int
            or not 0 <= body["index"] < len(items)
            or type(body["revision"]) is not int
            or body["choice"] not in (*INTENTS, None)
        ):
            raise HTTPException(422, "请选择一条有效样本和意图。")
        i, _ = items[body["index"]]
        with db.transaction() as conn:
            saved = _review(conn, key)
            if version != body["version"] or body["revision"] != saved["revision"]:
                raise HTTPException(409, "样本或标注已更新，请重新加载进度。")
            if body["choice"] is None:
                saved["choices"].pop(i, None)
            else:
                saved["choices"][i] = body["choice"]
            saved["revision"] += 1
            conn.execute("INSERT OR REPLACE INTO state VALUES(?,?,?)", (_REVIEW_NS, key, packed(saved)))
            return {"revision": saved["revision"], "done": len(saved["choices"])}

    @app.get(_REVIEW + "labels.json", dependencies=auth)
    def export_choices(version: str | None = None, revision: int | None = None, partial: bool = False):
        current, key, items = _blind_set(settings)
        with closing(db.connect()) as conn:
            saved = _review(conn, key)
        if version not in (None, current) or revision not in (None, saved["revision"]):
            raise HTTPException(409, "样本或标注已更新，请重新加载进度。")
        choices = saved["choices"]
        if partial and not choices:
            raise HTTPException(409, "当前没有已标注样本。")
        if partial and (version is None or revision is None):
            raise HTTPException(422, "部分导出需要当前题库和标注版本。")
        if not partial and any(choices.get(i) not in INTENTS for i, _ in items):
            raise HTTPException(409, "请先完成全部样本的标注。")
        return JSONResponse(
            {str(i): choices[str(i)] for i in range(1, len(items) + 1) if choices.get(str(i)) in INTENTS},
            headers={"Content-Disposition": 'attachment; filename="labels.json"'},
        )

    @app.get(PATH, dependencies=auth)
    def reasoning(audience: str):
        with closing(db.connect()) as conn:
            conn.execute("BEGIN")
            scope = _scope(conn, settings, audience)
            values, local = _settings(conn, settings, scope)
            return {"config": values, "overridden": local, "stats": _stats(conn, settings, scope)}

    @app.post(PATH, dependencies=auth)
    def configure(audience: str, body: dict):
        with db.transaction() as conn:
            scope = _scope(conn, settings, audience)
            if body == {"reset": True} and body["reset"] is True:
                if audience != "default":
                    conn.execute("DELETE FROM state WHERE namespace=? AND key=?", (NS, scope))
                    return {"ok": True}
                params = DEFAULTS
            else:
                if set(body) != set(DEFAULTS) or not all(check(k, v) for k, v in body.items()):
                    raise HTTPException(422, "请检查推理模式、档位和等待时间。")
                if body["mode"] == "smart" and any(
                    DEPTHS.index(body[k]) > DEPTHS.index(body["deep"]) for k in ("casual", "automatic")
                ):
                    raise HTTPException(422, "求问档位不能低于闲聊或主动接话档位。")
                params = body
            conn.execute("INSERT OR REPLACE INTO state VALUES(?,?,?)", (NS, scope, packed(params)))
            return {"ok": True}

    @app.post(PATH + "/correction", dependencies=auth)
    def correct(audience: str, body: dict):
        if (
            set(body) != {"id", "intent"}
            or type(body["id"]) is not int
            or not 0 < body["id"] < 2**63
            or body["intent"] not in (*INTENTS, None)
            or audience == "default"
        ):
            raise HTTPException(422, "请选择要更正的本轮分类。")
        with db.transaction() as conn:
            scope = _scope(conn, settings, audience)
            if scope not in _feedback_scopes(conn, settings):
                raise HTTPException(403, "该会话未获授权。")
            key = (settings.bot_qq, settings.owner_qq, scope, body["id"])
            # Prefer the durable vote if the turn has already aged out.
            row = conn.execute(
                """SELECT at,automatic,intent,route,effort FROM gpt_tier_corrections
                   WHERE bot=? AND owner=? AND scope=? AND id=?""",
                key,
            ).fetchone()
            if row is None:
                row = conn.execute(
                    """SELECT at,automatic,intent,route,effort FROM gpt_tier_turns
                       WHERE bot=? AND scope=? AND id=? AND at>=?""",
                    (settings.bot_qq, scope, body["id"], time.time() - WEEK),
                ).fetchone()
            if row is None:
                raise HTTPException(404, "没有可更正的记录。")
            if body["intent"] in (None, row["intent"]):
                conn.execute(
                    "DELETE FROM gpt_tier_corrections WHERE bot=? AND owner=? AND scope=? AND id=?", key
                )
            else:
                conn.execute(
                    """INSERT INTO gpt_tier_corrections
                           (bot,owner,scope,id,at,automatic,intent,route,effort,correction)
                       VALUES(?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(bot,owner,scope,id) DO UPDATE SET correction=excluded.correction""",
                    (*key, *row, body["intent"]),
                )
        return {"ok": True}
