"""A relay outbox entry references immutable local item IDs, never raw QQ segments."""

import hashlib
import json
import re
from contextlib import closing

from .relay_art import accepts_art_item, art_intake_only, is_art_album
from .relay_topics import eligible
from .relay_v2 import ART, art_approval_matches, display_category
from .memory_privacy import _PRIVACY_URL_RE, contains_private_link, redact_privacy
from .napcat import _inline, _json_bytes, _NERONET_JSON_BUDGET
from .profile_memory import ProfileError, packed, state
from .relay_state import config, ident, ids, in_hours, require, scope, targets

WEEK = 7 * 86400
RECOVERY_INTERVAL = 120

# Missing outbox rows and transport failures without a definitive rejection
# cannot prove that QQ did not receive a message. Apply this to manual sends too.
POSSIBLY_SENT = """(o.status IS NULL OR o.status IN ('pending','sending','sent','uncertain')
                   OR coalesce(d.receipt,'')!='' OR
                   (d.attempted IS NOT NULL AND coalesce(o.last_error,'')!='onebot_rejected'))"""


def active(c, s, cfg, gid, *, rev=None):
    from .relay_state import directory

    src = cfg["sources"].get(str(gid))
    return bool(src and src["enabled"] and (rev is None or rev == src["rev"]) and str(gid) in directory(c, s))


def available(c, s, group, uid):
    return str(uid) != str(s.bot_qq) and (
        not state(c, "features", "blacklist", True)
        or not c.execute(
            "SELECT 1 FROM group_reply_blacklist WHERE bot_id=? AND user_id=? AND group_id IN(0,?)",
            (s.bot_qq, uid, group),
        ).fetchone()
    )


def material(c, s, cache, keys, *, automatic=False):
    rows = []
    for key in ids(keys):
        row = cache.get(key)
        require(
            row
            and eligible(row)
            and (not automatic or not row["historical"])
            and available(c, s, row["gid"], row["uid"]),
            "素材已失效、不可用或已排除，请重新选择。",
            409,
        )
        rows.append(row)
    require(len({r["gid"] for r in rows}) == 1, "一批只能取自同一个来源群。")
    return sorted(rows, key=lambda r: r["at"])


def delivery_mode(item, category):
    """Select the wire shape after the model/owner has classified the original."""
    return "images_only" if item["kind"] == "forward" and category == ART else "original"


def manual_modes(c, s, cache, items):
    """Read both library and classic picks. Neither can widen the other's scope."""
    forwards = [row["id"] for row in items if row["kind"] == "forward"]
    categories = cache.delivery_categories(forwards)
    if forwards:
        marks = ",".join("?" for _ in forwards)
        # Classic trial and automatic decisions live in the bot DB, separately
        # from library assessments. The same item can be previewed from either.
        picks = c.execute(
            f"""SELECT json_extract(pick,'$.ids[0]'),json_extract(pick,'$.lane'),json_extract(pick,'$.category')
                FROM relay_decisions WHERE scope=? AND json_valid(pick)
                AND json_extract(pick,'$.ids[0]') IN ({marks})""",
            (scope(s), *forwards),
        )
        for key, lane, label in picks:
            if lane == "art" or display_category(label) == ART:
                categories[key] = ART
    return {row["id"]: delivery_mode(row, categories.get(row["id"])) for row in items}


def _rule_mode(item, rule):
    if rule.get("lane") == "art":
        require(accepts_art_item(rule, item), "当前规则未允许该插画或写真图集。", 409)
        return delivery_mode(item, ART)
    return "original"


def anonymous(rows, *, delivery_mode="original"):
    """Rebuild safe plain content. Never emit a native mention, card, URL token or real UIN."""
    require(delivery_mode in ("original", "images_only"), "无效的投递方式。", 409)
    if delivery_mode == "images_only":
        require(len(rows) == 1 and is_art_album(rows[0]), "图集已失效或缺少原图。", 409)
        row = rows[0]
        require(not any(contains_private_link(n["text"]) for n in row["nodes"]), "素材中有私密链接。")
        images = [key for node in row["nodes"] for key in node["images"]]
        return [dict(id=row["id"], gid=row["gid"], at=row["at"], kind="image",
                     delivery_mode=delivery_mode, nodes=[dict(speaker="", text="", images=images)])]
    aliases = {}
    known = {str(v) for row in rows for v in (row["uid"], row["gid"])}
    names = sorted({row["name"] for row in rows if len(row["name"]) >= 2}, key=len, reverse=True)
    result = []
    for row in rows:
        nodes = []
        for node in row["nodes"]:
            k = node["speaker"]
            if k not in aliases:
                n = len(aliases)
                aliases[k] = "群友 " + (chr(65 + n) if n < 26 else str(n + 1))
            body = node["text"]
            require(not contains_private_link(body), "素材中有私密链接。")

            def scrub(value):
                value = redact_privacy(value, known_ids=known)
                for name in names:
                    value = value.replace(name, "某群友")
                return value

            # Validated public paths may include long numeric article IDs.
            segments, pos = [], 0
            for link in _PRIVACY_URL_RE.finditer(body):
                segments.extend((scrub(body[pos : link.start()]), link[0]))
                pos = link.end()
            body = " ".join(p for p in [*segments, scrub(body[pos:])] if p)
            body = re.sub(r"@(全体成员|everyone|all)\b", "某群友", body, flags=re.I)
            require(len(body) <= 3500 and (body or node["images"]), "内容过长或没有可发送的部分。")
            nodes.append(dict(speaker=aliases[k], text=body, images=node["images"]))
        entry = dict(id=row["id"], gid=row["gid"], at=row["at"], kind=row["kind"], nodes=nodes, delivery_mode=delivery_mode)
        if row.get("context_required"):
            ctx = row.get("context")
            require(
                row["kind"] == "image" and ctx and (ctx["before"] or ctx["after"]),
                "截图缺少有效的关联讨论，不能单独发送。",
                409,
            )
            entry["context"] = ctx
            for node in nodes:
                node["speaker"] = ctx["author"]
        result.append(entry)
    require(0 < sum(len(r["nodes"]) for r in result) <= 50, "一次最多搬运 50 个聊天节点，请拆分选择。")
    return result


def fingerprint(rows, *, delivery_mode="original"):
    return _digest(anonymous(rows, delivery_mode=delivery_mode))


def _digest(projected):
    return hashlib.sha256(packed(projected).encode()).hexdigest()


def _hashes(rows):
    return {
        "exact": [r["fingerprint"] for r in rows],
        "images": [v for r in rows for v in (*r.get("sha256s", []), *r.get("source_hashes", []))],
        "similar": [h for r in rows for h in r.get("phashes", []) if 6 <= int(h, 16).bit_count() <= 58],
    }


def _duplicate(a, b):
    return bool(
        set(a["exact"]).intersection(b["exact"])
        or set(a["images"]).intersection(b["images"])
        or any((int(x, 16) ^ int(y, 16)).bit_count() <= 4 for x in a["similar"] for y in b["similar"])
    )


def _quota(c, s, target, limit, now, *, omit=""):
    count = c.execute(
        "SELECT count(*) FROM relay_deliveries d JOIN outbox o ON o.dedupe_key='relay:'||d.id "
        "WHERE d.scope=? AND d.target=? AND d.id!=? AND o.status IN ('pending','sending','sent','uncertain') "
        "AND coalesce(d.attempted,d.at)>?",
        (scope(s), target, omit, now - 3600),
    ).fetchone()[0]
    return count < limit


def next_recovery_slot(c, owner, target, *, sending=False):
    # Queue pacing alone cannot prevent a burst after QQ reconnects. Also gate
    # real attempts, including retries after a definitive transport rejection.
    column = "d.attempted" if sending else "coalesce(d.attempted,d.at)"
    latest = c.execute(
        f"""SELECT max({column}) FROM relay_deliveries d
            JOIN relay_delivery_policy p ON p.scope=d.scope AND p.id=d.id
            JOIN outbox o ON o.dedupe_key='relay:'||d.id
            WHERE d.scope=? AND d.target=? AND p.mode='recovery'
              AND (d.attempted IS NOT NULL OR o.status IN ('pending','sending','sent','uncertain'))""",
        (owner, str(target)),
    ).fetchone()[0]
    return float(latest) + RECOVERY_INTERVAL if latest is not None else 0.0


def defer_recovery(c, s, row, now):
    """Called inside the dispatcher's last transaction, before committing a QQ attempt."""
    policy = c.execute(
        "SELECT mode FROM relay_delivery_policy WHERE scope=? AND id=?", (scope(s), row["body"])
    ).fetchone()
    if not policy or policy["mode"] != "recovery":
        return False
    due = next_recovery_slot(c, scope(s), row["target_id"], sending=True)
    if due <= now:
        return False
    c.execute(
        "UPDATE outbox SET status='pending', next_attempt=?, attempts=max(0, attempts-1) "
        "WHERE id=? AND status='sending'", (due, row["id"]),
    )
    return True


def enqueue(c, s, db, cfg, rows, destinations, now, *, rule=None, skipped=None, outcomes=None,
            hourly_limit=None, mode="", deadline=0, batch_id="", delivery_mode="original"):
    require(len(rows) == 1 and eligible(rows[0]), "一次只能发送一份原生合并转发或一条纯图片消息。")
    source = rows[0]["gid"]
    require(active(c, s, cfg, source), "请先启用采集。", 409)
    require(cfg["blind"].get("model"), "请先完成盲测并选定模型。", 409)
    require(
        set(destinations) <= targets(c, s) and source not in destinations, "目标群未授权或与来源相同。", 403
    )
    if rule:
        require(
            rule["enabled"]
            and in_hours(rule, now)
            and set(destinations) <= set(rule["targets"])
            and source in rule["sources"]
            and (mode == "catchup" and batch_id or not any(i["historical"] for i in rows)),
            "当前规则已暂停。",
            409,
        )
        delivery_mode = _rule_mode(rows[0], rule)
    hashes = _hashes(rows)
    hashes["projection"] = {"version": 1, "delivery_mode": delivery_mode}
    snapshot = fingerprint(rows, delivery_mode=delivery_mode)
    queued = []
    for target in destinations:
        cap = int(hourly_limit) if hourly_limit is not None else (rule["hourly"] if rule else 6)
        if not _quota(c, s, target, cap, now):
            if not rule or mode == "catchup":
                raise ProfileError("目标群已达每小时发送上限。", 409)
            if skipped is not None:
                skipped.add("hourly_limit")
            if outcomes is not None:
                outcomes[str(target)] = "hourly_limit"
            continue
        previous = c.execute(
            "SELECT d.hashes FROM relay_deliveries d LEFT JOIN outbox o ON o.dedupe_key='relay:'||d.id "
            f"WHERE d.scope=? AND d.target=? AND d.at>? AND {POSSIBLY_SENT}",
            (scope(s), target, now - WEEK),
        )
        if any(_duplicate(hashes, json.loads(r[0])) for r in previous):
            if not rule:
                raise ProfileError("目标群近七天已有相同或相似内容。", 409)
            if skipped is not None:
                skipped.add("duplicate")
            if outcomes is not None:
                outcomes[str(target)] = "duplicate"
            continue
        key = ident()
        c.execute(
            "INSERT INTO relay_deliveries(scope,id,gid,target,at,ids,rule,revision,source_rev,fingerprint,hashes)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                scope(s),
                key,
                source,
                target,
                now,
                packed([r["id"] for r in rows]),
                rule["id"] if rule else "",
                rule["rev"] if rule else 0,
                cfg["sources"][source]["rev"],
                snapshot,
                packed(hashes),
            ),
        )
        if mode:
            c.execute(
                "INSERT INTO relay_delivery_policy(scope,id,mode,deadline,batch_id) VALUES(?,?,?,?,?)",
                (scope(s), key, mode, deadline, batch_id),
            )
        expires = min(now + 900, deadline) if deadline else now + 900
        db.enqueue("relay:" + key, "group", int(target), key, expires, c, message_format="image_forward")
        queued.append(key)
        if outcomes is not None:
            outcomes[str(target)] = "queued"
    return queued


def _fetch(c, s, cache, row, now):
    data = c.execute(
        "SELECT * FROM relay_deliveries WHERE scope=? AND id=?", (scope(s), row["body"])
    ).fetchone()
    require(
        data
        and row["dedupe_key"] == "relay:" + data["id"]
        and row["message_format"] == "image_forward"
        and row["target_kind"] == "group"
        and str(row["target_id"]) == data["target"]
        and data["target"] in targets(c, s)
        and data["gid"] != data["target"],
        "目标不可用。",
    )
    cfg = config(c, s)
    policy = c.execute(
        "SELECT * FROM relay_delivery_policy WHERE scope=? AND id=?", (scope(s), data["id"])
    ).fetchone()
    if policy:
        require(not policy["cancelled"] and (not policy["deadline"] or now < policy["deadline"]),
                "补发已取消或自动投递已过期。")
        require(cfg["v2"]["enabled"] and not cfg["v2"]["paused"], "V2 已停用或暂停。")
    require(
        active(c, s, cfg, data["gid"], rev=data["source_rev"]) and cfg["blind"].get("model"), "授权变化。"
    )
    r = None
    if data["rule"]:
        r = cfg["rules"].get(data["rule"])
        require(
            r
            and r["enabled"]
            and r["rev"] == data["revision"]
            and data["target"] in r["targets"]
            and data["gid"] in r["sources"]
            and r["model"] == cfg["blind"]["model"]
            and in_hours(r, now),
            "规则已变化。",
        )
    catchup = policy and policy["mode"] == "catchup"
    rows = material(c, s, cache, json.loads(data["ids"]), automatic=bool(data["rule"] and not catchup))
    require(len(rows) == 1 and rows[0]["gid"] == data["gid"], "内容已变化。")
    item = rows[0]
    hashes = json.loads(data["hashes"])
    require(isinstance(hashes, dict), "投递快照无效。")
    projection = hashes.get("projection")
    expected = _rule_mode(item, r) if r else manual_modes(c, s, cache, rows)[item["id"]]
    if projection is None:
        # No old mixed forward carries proof of an image-only confirmation.
        # Keep legacy plain messages and standalone screenshots compatible.
        require(expected == "original" and not is_art_album(item), "旧版图集需要重新确认。")
        outgoing = anonymous(rows)
        for entry in outgoing:
            entry.pop("delivery_mode")
    else:
        require(isinstance(projection, dict) and projection.get("version") == 1, "投递快照版本无效。")
        mode = projection.get("delivery_mode")
        require(mode == expected, "投递范围已变化。")
        outgoing = anonymous(rows, delivery_mode=mode)
    require(_digest(outgoing) == data["fingerprint"], "内容已变化。")
    require(not rows[0].get("archived"), "表情包已归档（仅用于模型测试），禁止发送。")
    require(cache.allows_selection(rows[0]["id"], r),
            "素材待核、已跳过或分类与投递规则不一致。")
    # P0 final send-time guard: check V2 candidate/job stop states regardless of whether
    # V2 is currently enabled, so disabling V2 can never lift an existing reject/cancel/revoke.
    # V1 deliveries without V2 candidate/job rows and manual sends (no rule) stay compatible.
    if data["rule"] and cache.owner:
        from .relay_v2 import STOPPED_CANDIDATE_STATUSES

        item_id = rows[0]["id"]
        with cache._db() as rc:
            cand_row = rc.execute(
                "SELECT status,target_statuses,intake_assessment_id,outbound_assessment_id "
                "FROM relay_candidates WHERE owner=? AND item_id=? AND rule_id=?",
                (cache.owner, item_id, data["rule"]),
            ).fetchone()
            stopped_job = rc.execute(
                "SELECT 1 FROM relay_evaluation_jobs WHERE owner=? AND item_id=? "
                "AND ((stage='intake' AND rule_id='') OR (stage IN ('context','outbound','delivery') AND rule_id=?)) "
                "AND (status IN ('cancelled','excluded','revoked') OR paused=1 "
                "OR (?=0 AND (review_only=1 OR (rule_rev>0 AND rule_rev!=?)))) LIMIT 1",
                (cache.owner, item_id, data["rule"], int(bool(catchup)), data["revision"]),
            ).fetchone()
        require(stopped_job is None, "任务已取消、拒绝或撤权。")
        if not catchup and art_intake_only(r):
            src = cfg["sources"][item["gid"]]
            require(policy and src.get("models") and src.get("images"), "来源图片授权已变化。")
            intake = cache.latest_assessment(item_id, "intake", rule_id="")
            require(art_approval_matches(cand_row, item, intake, r, cfg["v2"]), "当前初评已失效。")
        if cand_row is not None:
            require(cand_row["status"] not in STOPPED_CANDIDATE_STATUSES, "候选已取消、拒绝或撤权。")
            try:
                ts = json.loads(cand_row["target_statuses"] or "{}")
            except (TypeError, ValueError):
                ts = {}
            require(
                isinstance(ts, dict) and ts.get(str(data["target"])) not in
                (STOPPED_CANDIDATE_STATUSES | {"sent", "delivery_uncertain", "duplicate"}),
                "该目标群投递已停止。",
            )
    return outgoing


def permitted(s, db, cache, row):
    try:
        with closing(db.connect()) as c:
            _fetch(c, s, cache, row, cache.clock())
            return True
    except (ProfileError, ValueError, KeyError, TypeError):
        return False


def prepare(s, db, cache, row):
    with closing(db.connect()) as c:
        rows = _fetch(c, s, cache, row, cache.clock())
    nodes = []
    size = 0
    for item in rows:
        ctx = item.get("context", {})
        before = [dict(n, images=[]) for n in ctx.get("before", [])]
        after = [dict(n, images=[]) for n in ctx.get("after", [])]
        for node in [*before, *item["nodes"], *after]:
            content = []
            if node["text"]:
                content.append({"type": "text", "data": {"text": node["text"]}})
            for key in node["images"]:
                image = cache.image(int(item["gid"]), key)
                require(image, "图片不可用。")
                size += len(image[0])
                require(size <= 24 * 1024**2, "图片总大小超限。")
                content.append({"type": "image", "data": {"file": _inline(image[0])}})
            nodes.append(
                {"type": "node", "data": {"name": node["speaker"], "uin": str(s.bot_qq), "content": content}}
            )
    forward = len(nodes) > 1 or rows[0]["kind"] == "forward"
    params = {"group_id": row["target_id"]}
    if forward:
        params["messages"] = nodes
    else:
        params["message"] = nodes[0]["data"]["content"]
    require(_json_bytes(params) <= _NERONET_JSON_BUDGET, "超出单次发送限制。")
    return ("send_group_forward_msg" if forward else "send_group_msg"), params
