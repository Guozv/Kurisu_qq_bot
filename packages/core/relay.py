"""Owner-only control plane for group-to-group curated relay."""

import hashlib
import json
import re
import time
from contextlib import closing
from datetime import datetime

from .profile_memory import ProfileError, number, packed, state, text
from .relay_cache import RelayCache
from .relay_decisions import prefiltered_count, recent
from .relay_pool import totals
from .relay_delivery import active, anonymous, enqueue, fingerprint, material
from .relay_state import (
    BJ,
    KINDS,
    SCHEMA,
    allowed,
    blind_stats,
    bool_field,
    config,
    detach,
    directory,
    group_ids,
    ident,
    ids,
    invalidate,
    require,
    rule_config,
    save,
    scope,
    targets,
)
from .reply_blacklist import GroupReplyBlacklist


def _snapshot(item, *, with_context=False):
    result = {key: item[key] for key in ("gid", "id", "kind", "at", "nodes")}
    if with_context:
        result["context_required"] = True
        if item.get("context"):
            result["context"] = item["context"]
    return result


def _selection(rows, result):
    category = result.get("category", "")
    items = [_snapshot(i, with_context=category == "上下文截图") for i in rows if i["id"] in result["ids"]]
    return {"ids": result["ids"], "category": category, "items": items}


def _comparison(c, s, cache, trial):
    rows = material(c, s, cache, json.loads(trial["candidates"]))
    a, b = json.loads(trial["first"]), json.loads(trial["second"])
    if not trial["vote"]:
        for pick in (a, b):
            if pick.get("category") == "上下文截图":
                require(
                    any(r.get("context") and r["id"] in pick["ids"] for r in rows),
                    "关联讨论已失效，系统会自动补充样本。",
                    409,
                )
    return dict(
        id=trial["id"],
        items=[_snapshot(i) for i in rows],
        a=_selection(rows, a),
        b=_selection(rows, b),
        images_omitted=bool(a.get("images_omitted")),
    )


class RelayStore:
    def __init__(self, settings, db, *, clock=time.time):
        self.s, self.db, self.clock = settings, db, clock
        self.key = scope(settings)
        self.cache = RelayCache(settings, clock=clock)
        GroupReplyBlacklist(db, settings.bot_qq)
        db.execute_script(SCHEMA)

    def configured(self, gid):
        cfg = self.db.get_state("relay", self.key, {})
        return str(gid) in cfg.get("sources", {})

    def source(self, gid):
        with closing(self.db.connect()) as c:
            cfg = config(c, self.s)
            if active(c, self.s, cfg, gid):
                return cfg["sources"][str(gid)]

    def revoke(self, c, gid):
        cfg = config(c, self.s)
        if cfg["sources"] or cfg["rules"]:
            detach(c, self.s, cfg, str(gid), remove=True)
            save(c, self.s, cfg)

    def items(self, gid="", kind="", query="", offset=0, limit=40, sort="recent", category=""):
        require(sort in ("recent", "score_desc", "score_asc"))
        require(kind in KINDS or not kind)
        require(0 <= offset <= 10000000 and 1 <= limit <= 80)
        cfg = self.db.get_state("relay", self.key, {})
        sources = cfg.get("sources", {})
        if gid:
            require(gid in sources, "未登记的来源。", 403)
        if not sources:
            return {"items": [], "total": 0}
        rows, total, reviewed = self.cache.review_items(
            [gid] if gid else sources,
            query=text(query, 80),
            kind=kind,
            offset=offset,
            limit=limit,
            sort=sort,
            category=text(category, 12),
        )
        if not total:
            return {"items": [], "total": 0}
        return dict(items=rows, total=total, reviewed=reviewed)

    def image(self, gid, key):
        require(self.configured(gid), "来源已移除。", 403)
        image = self.cache.image(gid, key)
        require(image, "图片已过期。", 404)
        return image

    def _blind(self, c, cfg, now):
        trial_rows = c.execute("SELECT * FROM relay_trials WHERE scope=? ORDER BY at", (self.key,)).fetchall()
        result = blind_stats(c, self.s, now)
        blind = dict(running=False, report="", model="")
        blind.update(cfg["blind"])
        blind.update(
            total=20,
            ready=len(trial_rows),
            voted=sum(bool(r["vote"]) for r in trial_rows),
            current=None,
            results=result,
        )
        if result:
            result["examples"] = []
        for row in trial_rows:
            if row["gid"] not in cfg["sources"]:
                continue
            if not row["vote"] and not blind["current"]:
                try:
                    blind["current"] = _comparison(c, self.s, self.cache, row)
                except ProfileError:
                    continue
            elif result and len(result["examples"]) < 5:
                try:
                    view = _comparison(c, self.s, self.cache, row)
                except ProfileError:
                    continue
                first = json.loads(row["first"])["model"]
                if view["a"] != view["b"] or row["vote"] == "neither":
                    winner = {"a": first, "b": json.loads(row["second"])["model"]}.get(
                        row["vote"], row["vote"]
                    )
                    example = dict(id=row["id"], vote=winner)
                    example[first] = view["a"]
                    example[json.loads(row["second"])["model"]] = view["b"]
                    result["examples"].append(example)
        if blind["running"] and blind["ready"] < 20:
            counts, retry = totals(c, self.s, self.cache, cfg, now)
            blind["pool"] = counts
            if blind.get("retry_at", 0) <= now:
                blind["retry_at"] = 0
                if not counts["available"]:
                    if counts["settling"]:
                        blind["report"] = "正在等待新素材满 30 秒。"
                    elif counts["waiting"]:
                        blind.update(report="其余候选在等待重试，新素材会优先处理。", retry_at=retry)
                    elif counts["history"]:
                        blind["report"] = "新消息已筛完，可以从暂存库取样或等待新消息。"
                    elif cfg["probe"].get("available") and not cfg["probe"].get("vision"):
                        blind["report"] = "Qwen 暂时只支持文字，正在等待可比较的合并转发。"
                    else:
                        blind["report"] = "暂无新的合格素材，收到新素材后会自动继续。"
        elif blind["ready"] == 20 and not result:
            blind.update(report="已生成全部 20 组，请完成剩余投票。", retry_at=0)
        return blind

    def view(self):
        now = self.clock()
        today = datetime.fromtimestamp(now, BJ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        with closing(self.db.connect()) as c:
            c.execute("BEGIN")
            cfg = config(c, self.s)
            names, permitted = directory(c, self.s), allowed(c, self.s)
            groups = [
                dict(id=g, name=names.get(g, "群 " + g), joined=g in names, allowed=g in permitted)
                for g in sorted(names.keys() | permitted | cfg["sources"].keys())
            ]
            stats = self.cache.stats()
            scored, skipped = c.execute(
                "SELECT count(*) FILTER (WHERE status IN ('picked','skipped','queued')), "
                "count(*) FILTER (WHERE status='skipped') FROM relay_decisions WHERE scope=? AND rule!='' AND at>=?",
                (self.key, today),
            ).fetchone()
            sent = c.execute(
                "SELECT count(*) FROM relay_deliveries WHERE scope=? AND attempted>=? "
                "AND receipt IS NOT NULL",
                (self.key, today),
            ).fetchone()[0]
            filtered = prefiltered_count(c, self.key, today)
            stats.update(today_scored=scored, today_sent=sent, today_skipped=skipped, prefiltered=filtered)
            deliveries = [
                dict(r)
                for r in c.execute(
                    "SELECT d.id,d.gid,d.target,d.at,json_array_length(d.ids) AS count,o.status,o.last_error AS error "
                    "FROM relay_deliveries d JOIN outbox o ON o.dedupe_key='relay:'||d.id "
                    "WHERE d.scope=? ORDER BY d.at DESC LIMIT 100",
                    (self.key,),
                )
            ]
            jobs = [
                dict(r)
                for r in c.execute(
                    "SELECT action,status,message,at FROM relay_requests WHERE scope=? AND action IN "
                    "('probe','backfill','trial') ORDER BY at DESC LIMIT 12",
                    (self.key,),
                )
            ]
            picks = []
            for row in c.execute(
                "SELECT * FROM relay_decisions WHERE scope=? AND pick!='' ORDER BY at DESC LIMIT 40",
                (self.key,),
            ):
                if row["gid"] not in cfg["sources"]:
                    continue
                pick = json.loads(row["pick"])
                try:
                    rows = material(c, self.s, self.cache, pick["ids"])
                except ProfileError:
                    continue
                rule = cfg["rules"].get(row["rule"], {})
                pick.setdefault("lane", rule.get("lane", "fun"))
                picks.append(
                    dict(
                        **pick,
                        id=row["id"],
                        items=rows,
                        at=row["at"],
                        rule=rule.get("name", "已移除规则"),
                        status=row["status"],
                    )
                )
            return dict(
                groups=groups,
                sources=list(cfg["sources"].values()),
                rules=list(cfg["rules"].values()),
                jobs=jobs,
                picks=picks,
                decisions=recent(c, self.key, cfg),
                deliveries=deliveries,
                stats=stats,
                blind=self._blind(c, cfg, now),
                probe=cfg["probe"] or dict(available=False, vision=False, detail="尚未验证 Qwen 能力。"),
            )

    def action(self, action, data):
        require(self.s.bot_qq and self.s.owner_qq, "主人或机器人账号未配置。", 403)
        op = data.get("operation_id")
        require(isinstance(op, str) and re.fullmatch("[A-Za-z0-9_-]{8,90}", op))
        digest = hashlib.sha256(packed([action, data]).encode()).hexdigest()
        now = self.clock()
        clear = None
        with self.db.transaction() as c:
            session = state(c, "personal_delivery", "active", {})
            if session:
                require(
                    session.get("bot") == self.s.bot_qq and session.get("owner") == self.s.owner_qq,
                    "机器人或主人已变更。",
                    403,
                )
            prior = c.execute(
                "SELECT digest,message FROM relay_requests WHERE scope=? AND op=?", (self.key, op)
            ).fetchone()
            if prior:
                require(prior["digest"] == digest, "操作编号不匹配。", 409)
                return {"message": prior["message"]}
            cfg = config(c, self.s)
            if action in ("source", "clear", "rule", "remove", "select_model", "send", "delete"):
                require(data.get("confirmed") is True, "请确认本次操作。", 409)
            status, params = "done", {}
            msg = "已保存。"
            extra = {}
            if action in ("source", "clear", "backfill"):
                gid = str(number(data.get("gid")))
                src = cfg["sources"].get(gid)
                if action == "backfill":
                    count = data.get("count")
                    require(type(count) is int and count in (50, 100, 200, 500))
                    require(active(c, self.s, cfg, gid), "请启用采集。", 409)
                    params = dict(gid=gid, count=count, rev=src["rev"])
                    status, msg = "queued", "历史补拉已排队，仅进入素材库。"
                else:
                    require(
                        number(data.get("rev"), zero=True) == (src or {}).get("rev", 0),
                        "来源配置已变化，请刷新。",
                        409,
                    )
                    if action == "clear":
                        require(src, "来源未登记。")
                        detach(c, self.s, cfg, gid, remove=True)
                        clear = gid
                        msg = "已关闭来源、取消相关队列并清除暂存素材。"
                    else:
                        enabled = bool_field(data, "enabled")
                        if enabled:
                            require(gid in directory(c, self.s, fresh=now), "机器人未加入该群。", 403)
                        else:
                            require(src)
                        models, images = bool_field(data, "models"), bool_field(data, "images")
                        require(not images or models, "允许图像筛选前请先确认模型授权。")
                        detach(c, self.s, cfg, gid)
                        cfg["sources"][gid] = dict(
                            gid=gid,
                            enabled=enabled,
                            models=models,
                            images=images,
                            rev=cfg["revision"],
                            report="",
                            since=now,
                        )
                        msg = ("来源已启用。" if enabled else "来源已暂停。") + "相关自动规则需手动启用。"
            elif action in ("probe", "trial"):
                if action == "trial":
                    r = cfg["rules"].get(text(data.get("id"), 64))
                    require(r and r["rev"] == data.get("rev"), "规则已变更。", 409)
                    params = dict(id=r["id"], rev=r["rev"])
                status, msg = "queued", "任务已排队，请稍后查看结果。"
            elif action in ("rule", "remove"):
                if action == "rule":
                    r = rule_config(data.get("rule"), cfg, targets(c, self.s), now)
                    cfg["rules"][r["id"]] = r
                else:
                    r = cfg["rules"].get(text(data.get("id"), 64))
                    require(r and r["rev"] == data.get("rev"), "规则已变更。", 409)
                    cfg["rules"].pop(r["id"])
                    msg = "已删除规则。"
                invalidate(c, self.s, rule_id=r["id"])
            elif action == "blind_start":
                blind = cfg["blind"]
                require(not blind.get("model") and not blind_stats(c, self.s, now), "已完成本轮对比。", 409)
                require(
                    any(r["enabled"] and r["models"] for r in cfg["sources"].values()),
                    "请先启用至少一个来源的模型筛选授权。",
                    409,
                )
                if data.get("history_source"):
                    g = str(number(data["history_source"]))
                    require(
                        data.get("confirmed") is True
                        and active(c, self.s, cfg, g)
                        and cfg["sources"][g]["models"],
                        "使用暂存历史进行盲测必须确认来源与模型授权。",
                        403,
                    )
                    blind["history_source"] = g
                elif "history_source" in data:
                    blind.pop("history_source", None)
                blind.update(running=True, retry_at=0, report="等待同一批候选素材，盲测期间不发群。")
                msg = "已开始对比，将先用合成图片探测 Qwen。"
            elif action == "vote":
                vote = data.get("vote")
                require(vote in ("a", "b", "both", "neither"))
                row = c.execute(
                    "SELECT * FROM relay_trials WHERE scope=? AND id=? AND vote=''",
                    (self.key, text(data.get("id"), 64)),
                ).fetchone()
                require(row, "样本已过期或已投票。", 409)
                _comparison(c, self.s, self.cache, row)
                c.execute(
                    "UPDATE relay_trials SET vote=? WHERE scope=? AND id=?", (vote, self.key, row["id"])
                )
                if blind_stats(c, self.s, now):
                    cfg["blind"].update(running=False, report="20 组对比已完成，请选择正式模型。")
                msg = "已记录这一票。"
            elif action == "select_model":
                model = data.get("model")
                require(model in ("qwen", "gpt") and blind_stats(c, self.s, now), "请先完成 20 组投票。", 409)
                cfg["blind"].update(model=model, running=False, report="已选择正式模型，请单独启用转发规则。")
                for r in cfg["rules"].values():
                    if r["enabled"]:
                        r.update(enabled=False, rev=r["rev"] + 1)
                invalidate(c, self.s)
                cfg["revision"] += 1
                msg = cfg["blind"]["report"]
            elif action in ("exclude", "delete"):
                keys = ids(data.get("ids"))
                for key in keys:
                    row = self.cache.get(key)
                    require(row and row["gid"] in cfg["sources"], "素材已失效。", 409)
                for key in keys:
                    if action == "delete" or data.get("excluded") is True:
                        c.execute(
                            "UPDATE outbox SET status='cancelled' WHERE status='pending' AND dedupe_key IN "
                            "(SELECT 'relay:'||d.id FROM relay_deliveries d,json_each(d.ids) i "
                            "WHERE d.scope=? AND i.value=?)",
                            (self.key, key),
                        )
                    if action == "delete":
                        self.cache.delete(key)
                    else:
                        self.cache.exclude(key, bool_field(data, "excluded"))
                msg = "已更新暂存素材。"
            elif action == "preview":
                require(cfg["blind"].get("model"), "请先完成盲测并选择模型。", 409)
                rows = material(c, self.s, self.cache, ids(data.get("ids"), 1))
                gid = rows[0]["gid"]
                if "pick_id" in data:
                    selected = c.execute(
                        "SELECT pick FROM relay_decisions WHERE scope=? AND gid=? AND id=? AND pick!=''",
                        (self.key, gid, text(data["pick_id"], 64)),
                    ).fetchone()
                    pick = json.loads(selected["pick"]) if selected else {}
                    require(pick.get("ids") == data["ids"], "精选记录已变化，请刷新。", 409)
                    if pick.get("category") == "上下文截图":
                        require(rows[0].get("context"), "关联讨论已过期，请重新筛选。", 409)
                dest = group_ids(data.get("targets"))
                require(
                    active(c, self.s, cfg, gid) and set(dest) <= targets(c, self.s) and gid not in dest,
                    "请检查来源和目标群。",
                    403,
                )
                token = ident()
                params = dict(
                    targets=dest, token=token, ids=data["ids"], digest=fingerprint(rows), rev=cfg["revision"]
                )
                extra = dict(token=token, items=anonymous(rows), targets=dest)
                msg = "请核对图片中是否有敏感信息。预览 5 分钟内有效。"
            elif action == "send":
                token = text(data.get("token"), 64)
                row = c.execute(
                    "SELECT * FROM relay_requests WHERE scope=? AND action='preview' AND at>? "
                    "AND status='done' AND json_extract(params,'$.token')=?",
                    (self.key, now - 300, token),
                ).fetchone()
                require(row, "预览已过期或已确认。", 409)
                preview = json.loads(row["params"])
                rows = material(c, self.s, self.cache, preview["ids"])
                require(
                    cfg["revision"] == preview["rev"] and fingerprint(rows) == preview["digest"],
                    "素材或授权变化，请重新预览。",
                    409,
                )
                enqueue(c, self.s, self.db, cfg, rows, preview["targets"], now)
                c.execute(
                    "UPDATE relay_requests SET status='used' WHERE op=? AND scope=?", (row["op"], self.key)
                )
                msg = "已进入队列，请在发送记录核对投递结果。"
            else:
                raise ProfileError("未知的搬运操作。")
            if status == "queued":
                require(
                    not c.execute(
                        "SELECT 1 FROM relay_requests WHERE scope=? AND action=? AND params=? "
                        "AND status IN ('queued','running')",
                        (self.key, action, packed(params)),
                    ).fetchone(),
                    "相同任务正在处理。",
                    409,
                )
            save(c, self.s, cfg)
            c.execute(
                "INSERT INTO relay_requests VALUES(?,?,?,?,?,?,?,?)",
                (self.key, op, action, digest, packed(params), status, msg, now),
            )
        if clear:
            self.cache.clear(clear)
        return dict(message=msg, **extra)
