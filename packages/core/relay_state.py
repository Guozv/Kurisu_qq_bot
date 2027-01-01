"""Persistent relay permissions and work references. Never store chat bodies here."""

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import re
import secrets

from .personal_delivery import put, state
from .profile_memory import ProfileError, number, text
from .relay_art import ART_STANDARD, ILLUSTRATION_DEFAULTS, ILLUSTRATION_STANDARD, PREVIOUS_ART_STANDARD
from .relay_v2 import (
    FUN_STANDARD, LEGACY_FUN_STANDARDS, LEGACY_PROMPT_VERSIONS, OUTBOUND_MODELS,
    PROMPT_VERSION, display_category, normalize_v2_config,
)

BJ = timezone(timedelta(hours=8))
KINDS = {"image", "forward"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS relay_requests (
 scope TEXT, op TEXT, action TEXT, digest TEXT, params TEXT, status TEXT, message TEXT,
 at REAL, PRIMARY KEY(scope,op)
);
CREATE INDEX IF NOT EXISTS relay_queue ON relay_requests(scope,status,at);
CREATE TABLE IF NOT EXISTS relay_trials (
 scope TEXT, id TEXT, gid TEXT, at REAL, candidates TEXT, first TEXT, second TEXT, vote TEXT DEFAULT '',
 PRIMARY KEY(scope,id)
);
CREATE TABLE IF NOT EXISTS relay_decisions (
 scope TEXT, id TEXT, gid TEXT, at REAL, rule TEXT, batch TEXT, pick TEXT, status TEXT,
 PRIMARY KEY(scope,id)
);
CREATE INDEX IF NOT EXISTS relay_decisions_time ON relay_decisions(scope,at);
CREATE TABLE IF NOT EXISTS relay_decision_details (
 scope TEXT NOT NULL, id TEXT NOT NULL, lane TEXT NOT NULL, model TEXT NOT NULL,
 code TEXT NOT NULL, score INTEGER, threshold INTEGER NOT NULL,
 PRIMARY KEY(scope,id),
 FOREIGN KEY(scope,id) REFERENCES relay_decisions(scope,id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS relay_deliveries (
 scope TEXT, id TEXT, gid TEXT, target TEXT, at REAL, ids TEXT, rule TEXT, revision INTEGER, source_rev INTEGER,
 fingerprint TEXT, hashes TEXT, receipt TEXT, attempted REAL, PRIMARY KEY(scope,id)
);
CREATE INDEX IF NOT EXISTS relay_deliveries_time ON relay_deliveries(scope,target,at);
CREATE TABLE IF NOT EXISTS relay_delivery_policy (
 scope TEXT NOT NULL, id TEXT NOT NULL, mode TEXT NOT NULL,
 deadline REAL NOT NULL DEFAULT 0, batch_id TEXT NOT NULL DEFAULT '',
 cancelled INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(scope,id),
 FOREIGN KEY(scope,id) REFERENCES relay_deliveries(scope,id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS relay_policy_batch ON relay_delivery_policy(scope,batch_id);
"""


def ident():
    return secrets.token_hex(12)


def scope(s):
    return f"{s.bot_qq}:{s.owner_qq}"


def _upgrade_scoring(cfg):
    """Only known defaults change. Keep source permissions, revisions and custom settings untouched."""
    changed = False
    for rule in cfg.get("rules", {}).values():
        if rule.get("lane", "fun") == "fun" and rule.get("standard") in LEGACY_FUN_STANDARDS:
            rule["standard"] = FUN_STANDARD
            changed = True
        if (rule.get("lane") == "art" and rule.get("art_portraits") is True
                and rule.get("standard") == PREVIOUS_ART_STANDARD):
            rule["standard"] = ART_STANDARD
            changed = True
    v2 = cfg.get("v2")
    if isinstance(v2, dict) and v2.get("prompt_version") in LEGACY_PROMPT_VERSIONS:
        v2["prompt_version"] = PROMPT_VERSION
        changed = True
    return changed


def migrate_scoring(c, s, *, now=None):
    cfg = state(c, "relay", scope(s), {})
    changed = _upgrade_scoring(cfg)
    # Establish a one-time boundary for existing sources without re-queuing
    # any older material or advancing the grant used by pending deliveries.
    for src in cfg.get("sources", {}).values():
        if "redact_text" not in src and now is not None:
            src.update(redact_text=False, text_rev=0, plain_since=now)
            changed = True
    if changed:
        save(c, s, cfg)


def config(c, s):
    cfg = state(c, "relay", scope(s), {"sources": {}, "rules": {}, "probe": {}, "blind": {}, "revision": 0})
    _upgrade_scoring(cfg)
    for source in cfg["sources"].values():
        source.setdefault("redact_text", False)
        source.setdefault("text_rev", 0)
    for rule in cfg["rules"].values():
        rule.setdefault("image_ocr", True)
        rule.setdefault("context_enabled", True)
        rule.setdefault("preferences_enabled", True)
    cfg["v2"] = normalize_v2_config(cfg.get("v2"))
    return cfg


@dataclass(frozen=True)
class SourceTextPolicy:
    source_rev: int
    text_rev: int
    redact_text: bool
    plain_since: float

    def allows_plain(self, row):
        # first_seen survives deferred collection. A later relaxation must not
        # turn items queued under redaction into plain text on their next try.
        return not self.redact_text and (
            not self.plain_since or row.get("first_seen", row.get("at", 0)) > self.plain_since
        )


def source_text_policy(db, settings, gid):
    """Snapshot only the grant and text revision, independent of delivery and scoring versions."""
    gid = str(gid)
    with closing(db.connect()) as c:
        c.execute("BEGIN")
        src = state(c, "relay", scope(settings), {}).get("sources", {}).get(gid)
        if not (src and src.get("enabled") is True and src.get("models") is True
                and gid in directory(c, settings)):
            return None
        return SourceTextPolicy(src["rev"], src.get("text_rev", 0), src.get("redact_text", False) is not False,
                                src.get("plain_since", 0))


def v2_config(cfg):
    return normalize_v2_config(cfg.get("v2"))


def image_ocr_required(cfg, gid):
    """Mixed or absent rules always keep OCR on for this source."""
    rules = [r for r in cfg["rules"].values() if r["enabled"] and gid in r["sources"]]
    return not rules or any(r.get("image_ocr", True) is not False for r in rules)


def save(c, s, cfg):
    put(c, "relay", scope(s), cfg)


def require(test, message="操作参数无效。", status=422):
    if not test:
        raise ProfileError(message, status)


def directory(c, s, *, fresh=None):
    data = state(c, "admin_workspace", f"{s.bot_qq}:groups", {})
    if fresh is not None:
        require(
            not data.get("error") and data.get("at", 0) >= fresh - 300,
            "请先刷新 QQ 群目录，再确认机器人仍在群内。",
            409,
        )
    return {str(r["id"]): r["name"] for r in data.get("items", [])}


def allowed(c, s):
    return {str(g) for g in state(c, "access", "groups", s.group_ids)}


def targets(c, s):
    return allowed(c, s).intersection(directory(c, s))


def ids(values, limit=40):
    require(isinstance(values, list) and 1 <= len(values) <= limit)
    require(all(isinstance(x, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", x) for x in values))
    require(len(set(values)) == len(values), "请勿重复选择。")
    return values


def group_ids(values):
    return [str(number(x)) for x in ids(values, 10)]


def bool_field(data, key):
    value = data.get(key)
    require(type(value) is bool)
    return value


def rule_config(raw, cfg, valid_targets, now):
    require(isinstance(raw, dict))
    rule_id = text(raw.get("id", ""), 64)
    old = cfg["rules"].get(rule_id)
    require(
        (not rule_id or old) and number(raw.get("rev"), zero=True) == (old or {}).get("rev", 0),
        "规则已更新，请刷新后再试。",
        409,
    )
    sources = group_ids(raw.get("sources"))
    dest = group_ids(raw.get("targets"))
    require(not set(sources).intersection(dest), "来源和目标不能是同一个群。")
    require(set(dest) <= valid_targets and set(sources) <= cfg["sources"].keys(), "群未加入或尚未授权。", 403)
    enabled = bool_field(raw, "enabled")
    image_ocr = raw.get("image_ocr", (old or {}).get("image_ocr", True))
    require(type(image_ocr) is bool, "请明确选择是否启用图片 OCR。")
    rule = dict(
        id=rule_id or ident(),
        rev=(old or {}).get("rev", 0) + 1,
        name=text(raw.get("name"), 48),
        lane=raw.get("lane", "fun"),
        sources=sources,
        targets=dest,
        model=raw.get("model"),
        enabled=enabled,
        since=now,
        standard=text(raw.get("standard", FUN_STANDARD if raw.get("lane", "fun") == "fun" else ""), 600),
        image_ocr=image_ocr,
        gpt_images=bool_field(raw, "gpt_images"),
    )
    require(image_ocr or not rule["gpt_images"], "关闭图片 OCR 时，不能将图片转交 GPT 兜底筛选。")
    require(rule["name"] and rule["model"] in ("qwen", "gpt") and rule["lane"] in ("fun", "art"))
    # Optional V2 rule extensions (preserve full V1 compatibility when omitted).
    if "outbound_model" in raw and raw["outbound_model"] not in (None, ""):
        require(raw["outbound_model"] in OUTBOUND_MODELS, "出库模型选项无效。")
        rule["outbound_model"] = raw["outbound_model"]
    elif old and old.get("outbound_model") in OUTBOUND_MODELS:
        rule["outbound_model"] = old["outbound_model"]
    if "intake_threshold" in raw and raw["intake_threshold"] not in (None, ""):
        it = raw["intake_threshold"]
        require(type(it) is int and 0 <= it <= 100, "入库门槛应为 0 至 100 的整数。")
        rule["intake_threshold"] = it
    elif old and type(old.get("intake_threshold")) is int:
        rule["intake_threshold"] = old["intake_threshold"]
    if "max_auto_age_hours" in raw and raw["max_auto_age_hours"] not in (None, ""):
        age_h = raw["max_auto_age_hours"]
        require(type(age_h) is int and 1 <= age_h <= 72, "自动投递最大素材年龄应为 1 至 72 小时。")
        rule["max_auto_age_hours"] = age_h
    elif old and type(old.get("max_auto_age_hours")) is int:
        rule["max_auto_age_hours"] = old["max_auto_age_hours"]
    for bkey in ("context_enabled", "preferences_enabled"):
        if bkey in raw:
            require(type(raw[bkey]) is bool, "请明确开关选项。")
            rule[bkey] = raw[bkey]
        else:
            rule[bkey] = (old or {}).get(bkey, True)
    if old and rule["lane"] != old.get("lane", "fun"):
        require(not enabled, "切换分类时请重新选择目标，保存后再启用。")
    for k in ("include", "exclude", "keywords", "blocked", "domains", "kinds"):
        values = raw.get(k, [])
        require(isinstance(values, list) and len(values) <= 40)
        rule[k] = list(
            dict.fromkeys(str(number(v)) if k in ("include", "exclude") else text(v, 80) for v in values)
        )
        require(all(rule[k]))
    direct = raw.get("art_intake_only", (old or {}).get("art_intake_only", False) if rule["lane"] == "art" else False)
    require(type(direct) is bool, "请明确选择是否仅初评分类。")
    require(not direct or rule["lane"] == "art", "仅涩图规则支持仅初评分类。")
    if rule["lane"] == "art":
        require(not direct or rule.get("outbound_model") != "manual", "人工审核和仅初评分类不能同时开启。")
        rule["art_intake_only"] = direct
        require(all(cfg["sources"][g]["images"] for g in sources), "插画来源必须单独授权图片筛选。")
        for option in ("art_portraits", "art_albums"):
            value = raw.get(option, (old or {}).get(option, False))
            require(type(value) is bool, "请明确选择写真及图集范围。")
            rule[option] = value
        require(not rule["art_albums"] or rule["art_portraits"], "打包图集需要先启用写真分类。")
        rule["kinds"] = ["image", "forward"] if rule["art_albums"] else ["image"]
        if rule["standard"] == PREVIOUS_ART_STANDARD:
            rule["standard"] = ART_STANDARD
        if rule["art_portraits"] and rule["standard"] in ILLUSTRATION_DEFAULTS:
            rule["standard"] = ART_STANDARD
        elif not rule["art_portraits"] and rule["standard"] == ART_STANDARD:
            rule["standard"] = ILLUSTRATION_STANDARD
    require(set(rule["kinds"]) <= KINDS and not set(rule["include"]).intersection(rule["exclude"]))
    require(
        all(re.fullmatch(r"[a-zA-Z0-9.-]+", d) for d in rule["domains"]), "请填写域名，不要包含网址路径。"
    )
    for key, low, high, default in [
        ("threshold", 1, 100, 70 if rule["lane"] == "art" else 75),
        ("repeats", 0, 999, 0),
        ("delay", 60, 3600, 60),
        ("hourly", 1, 30, 6),
    ]:
        value = raw.get(key, default)
        require(type(value) is int and low <= value <= high, "请检查分数、次数或延迟范围。")
        rule[key] = value
    for key in ("start", "end"):
        value = raw.get(key, "00:00")
        require(isinstance(value, str) and re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value))
        rule[key] = value
    if enabled:
        require(cfg["blind"].get("model") == rule["model"], "请完成 20 组盲测并选择对应的正式模型。", 409)
        require(
            all(cfg["sources"][g]["enabled"] and cfg["sources"][g]["models"] for g in sources),
            "请先启用来源并授权模型筛选。",
            409,
        )
        require(
            not rule["gpt_images"] or all(cfg["sources"][g]["images"] for g in sources),
            "请先给所有选中的来源授权发送图片。",
        )
        # An active path from any destination back to a source makes a forwarding loop.
        reachable = set(dest)
        while True:
            prior = len(reachable)
            for r in cfg["rules"].values():
                if r["id"] != rule_id and r["enabled"] and reachable.intersection(r["sources"]):
                    reachable.update(r["targets"])
            require(not reachable.intersection(sources), "这条规则会形成循环搬运。")
            if len(reachable) == prior:
                break
    return rule


def in_hours(rule, now):
    a, b = rule["start"], rule["end"]
    current = datetime.fromtimestamp(now, BJ).strftime("%H:%M")
    return (a <= current < b) if a < b else (current >= a or current < b)


def invalidate(c, s, *, gid=None, rule_id=None):
    """Cancel pending deliveries. A sender already rendering checks again before QQ I/O."""
    sql = "SELECT 'relay:'||id FROM relay_deliveries WHERE scope=?"
    args = [scope(s)]
    if gid:
        sql += " AND (gid=? OR target=?)"
        args.extend([gid, gid])
    if rule_id:
        sql += " AND rule=?"
        args.append(rule_id)
    c.execute(
        "UPDATE outbox SET status='cancelled' WHERE status='pending' AND dedupe_key IN (" + sql + ")", args
    )


def detach(c, s, cfg, gid, *, remove=False):
    invalidate(c, s, gid=gid)
    for r in cfg["rules"].values():
        if gid in r["sources"] or gid in r["targets"]:
            r.update(enabled=False, rev=r["rev"] + 1)
    if cfg["blind"].get("history_source") == gid:
        cfg["blind"].pop("history_source")
        cfg["blind"].update(running=False, retry_at=0, report="取样来源授权已变化，请重新确认范围。")
    if remove:
        cfg["sources"].pop(gid, None)
        c.execute("DELETE FROM relay_decisions WHERE scope=? AND gid=?", (scope(s), gid))
        c.execute("DELETE FROM relay_trials WHERE scope=? AND gid=? AND vote=''", (scope(s), gid))
    cfg["revision"] += 1


def blind_stats(c, s, now):
    rows = c.execute(
        "SELECT first,second,vote,at FROM relay_trials WHERE scope=? AND vote!=''", (scope(s),)
    ).fetchall()
    if len(rows) < 20:
        return None
    elapsed = max(3600, now - min(r["at"] for r in rows))
    report = dict(both=0, neither=0, same=0)
    for m in ("qwen", "gpt"):
        report[m] = dict(wins=0, calls=0, tokens=0, errors=0, ms=0, p95=0, daily=0)
    times = {"qwen": [], "gpt": []}
    for row in rows:
        a, b = json.loads(row["first"]), json.loads(row["second"])
        report["same"] += int(a["ids"] == b["ids"] and display_category(a.get("category")) == display_category(b.get("category")))
        vote = row["vote"]
        if vote in ("a", "b"):
            report[(a if vote == "a" else b)["model"]]["wins"] += 1
        else:
            report[vote] += 1
        for x in (a, b):
            model = x["model"]
            report[model]["tokens"] += x.get("tokens") or 0
            times[model].append(x["ms"])
    for key, values in times.items():
        errors = c.execute(
            "SELECT count(*) FROM relay_decisions WHERE scope=? AND status=?", (scope(s), key + "_error")
        ).fetchone()[0]
        if any(
            json.loads(row[side]).get("tokens") is None
            for row in rows
            for side in ("first", "second")
            if json.loads(row[side])["model"] == key
        ):
            report[key]["tokens"] = None
        report[key].update(
            ms=round(sum(values) / len(values)),
            p95=sorted(values)[18],
            calls=len(values),
            errors=errors,
            daily=round(len(values) * 86400 / elapsed, 1),
        )
    return report
