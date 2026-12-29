"""Bounded local candidate selection, blind paired evaluations and approved forwarding."""

import asyncio
from collections import Counter
from contextlib import closing
import json
import logging
import secrets
import time
from urllib.parse import urlsplit

from .agent_metrics import PREVIEW
from .memory_privacy import _PRIVACY_URL_RE
from .profile_memory import ProfileError, packed
from .relay import RelayStore, _comparison
from .relay_ai import RelayAI, RelayAIError
from .relay_capture import RelayCapture
from .relay_context import related
from .relay_delivery import WEEK, active, available, enqueue, material
from .relay_state import config, ident, in_hours, require, save, targets
from .relay_topics import cluster, eligible, text_candidate

logger = logging.getLogger(__name__)


def _body(row):
    return " ".join(n["text"] for n in row["nodes"]).casefold()


def _image(row):
    return any(n["images"] for n in row["nodes"])


def _triggers(r, rows, repeats):
    if not r:
        return True
    for row in rows:
        if (
            r["kinds"]
            and row["kind"] not in r["kinds"]
            or r["include"]
            and row["uid"] not in r["include"]
            or repeats[row["fingerprint"]] < r["repeats"]
        ):
            continue
        body = _body(row)
        if r["keywords"] and not any(w.casefold() in body for w in r["keywords"]):
            continue
        if r["domains"]:
            hosts = [urlsplit(m[0]).hostname or "" for m in _PRIVACY_URL_RE.finditer(body)]
            if not any(
                h == d.casefold() or h.endswith("." + d.casefold()) for h in hosts for d in r["domains"]
            ):
                continue
        return True
    return False


def _eligible(rows, rule, *, trial, vision, used, now, anchors, filtered, blind_history=False, blind=False):
    relevant = []
    for row in rows:
        if not eligible(row) or (row["historical"] and not (trial or blind_history)):
            continue
        if rule:
            if (rule["include"] and row["uid"] not in rule["include"]) or (
                rule["kinds"] and row["kind"] not in rule["kinds"]
            ):
                continue
            if row["uid"] in rule["exclude"] or any(w.casefold() in _body(row) for w in rule["blocked"]):
                continue
            if not trial and (row["at"] < rule["since"] or not in_hours(rule, row["at"])):
                continue
        if not vision and _image(row) and not (blind and text_candidate(row)):
            continue
        relevant.append(row)
    repeats = Counter(r["fingerprint"] for r in relevant)
    # Do not fill several blind slots with reposts of the same bundle.
    seen = {r["fingerprint"] for r in relevant if r["id"] in used}
    unique = []
    for r in relevant:
        if r["id"] in used:
            continue
        if r["fingerprint"] in seen:
            filtered.add(r["id"])
            continue
        seen.add(r["fingerprint"])
        unique.append(r)
    for group in cluster(unique):
        if not trial and group[-1]["at"] > now - (rule["delay"] if rule else 30):
            continue
        triggers = {r["id"] for r in group if _triggers(rule, [r], repeats)}
        if not triggers:
            filtered.update(r["id"] for r in group)
            continue
        anchors.update(triggers)
        yield group


class RelayRuntime(RelayStore):
    def __init__(self, app, *, clock=time.time):
        super().__init__(app.settings, app.db, clock=clock)
        self.capture = RelayCapture(app, self.cache, self.source)
        self.ai = RelayAI(app, self.cache)
        self.next_cleanup = self.blocked_until = self.probed = 0
        self.cursor = 0

    def _report(self, message):
        with self.db.transaction() as c:
            cfg = config(c, self.s)
            if cfg["blind"].get("running") and cfg["blind"].get("report") != message:
                cfg["blind"]["report"] = message
                save(c, self.s, cfg)

    def _allowed(self, gid, rev, rule, mode, keys):
        try:
            with closing(self.db.connect()) as c:
                cfg = config(c, self.s)
                if not active(c, self.s, cfg, gid, rev=rev) or not cfg["sources"][gid]["models"]:
                    return False
                if mode == "blind":
                    if not cfg["blind"].get("running"):
                        return False
                elif rule != cfg["rules"].get(rule["id"]) or rule["model"] != cfg["blind"].get("model"):
                    return False
                elif mode == "auto" and not (
                    rule["enabled"]
                    and in_hours(rule, self.clock())
                    and set(rule["targets"]) <= targets(c, self.s)
                ):
                    return False
                allow_history = mode == "trial" or (
                    mode == "blind" and cfg["blind"].get("history_source") == gid
                )
                material(c, self.s, self.cache, keys, automatic=not allow_history)
                return True
        except ProfileError:
            return False

    def _groups(self, gid, rule, mode, vision, pictures_only=False, blind_history=False):
        now = self.clock()
        trial = mode == "trial"
        since = 0 if mode != "auto" else max(rule["since"], now - 900 - rule["delay"])
        rows, _ = self.cache.list(int(gid), limit=500, since=since)
        used = set()
        with closing(self.db.connect()) as c:
            if mode == "blind":
                for r in c.execute(
                    "SELECT candidates FROM relay_trials WHERE scope=? AND gid=?", (self.key, gid)
                ):
                    used.update(json.loads(r[0]))
            if not trial:
                label = rule["id"] if rule else ""
                previously_filtered = set()
                for batch, status, at in c.execute(
                    "SELECT batch,status,at FROM relay_decisions WHERE scope=? AND gid=? AND rule=? AND at>?",
                    (self.key, gid, label, now - 86400),
                ):
                    if status == "prefiltered":
                        previously_filtered.update(json.loads(batch))
                    if status in ("trial", "prefiltered") or (status.endswith("_error") and at < now - 600):
                        continue
                    used.update(json.loads(batch))
            senders = {r["uid"] for r in rows}
            permitted = {uid for uid in senders if available(c, self.s, gid, uid)}
            rows = [r for r in reversed(rows) if r["uid"] in permitted]
        groups, anchors, filtered = [], set(), set()
        for g in _eligible(
            rows,
            rule,
            trial=trial,
            vision=vision,
            used=used,
            now=now,
            anchors=anchors,
            filtered=filtered,
            blind_history=blind_history,
            blind=mode == "blind",
        ):
            if (
                pictures_only
                and any(_image(r) for r in g)
                and not all(_image(r) and not _body(r).strip() for r in g)
            ):
                continue
            if sum(len(i) for i in groups) + len(g) > 40:
                break
            groups.append(g)
            if len(groups) == (2 if mode == "blind" else 4):
                break
        if not trial:
            filtered.difference_update(previously_filtered)
        if filtered and not trial:
            with self.db.transaction() as c:
                self._record(c, gid, rule["id"] if rule else "", list(filtered), None, "prefiltered")
        return groups, anchors

    async def _probe(self):
        outcome = await self.ai.probe()
        self.probed = self.clock()
        with self.db.transaction() as c:
            cfg = config(c, self.s)
            cfg["probe"] = dict(outcome, at=self.probed)
            save(c, self.s, cfg)
        return outcome

    def _record(self, c, gid, rule_id, keys, pick, status):
        c.execute(
            "INSERT INTO relay_decisions VALUES(?,?,?,?,?,?,?,?)",
            (
                self.key,
                ident(),
                gid,
                self.clock(),
                rule_id,
                packed(keys),
                packed(pick) if pick else "",
                status,
            ),
        )

    async def _screen(self, gid, src, cfg, *, rule=None, mode="blind"):
        trial = mode == "trial"
        blind = mode == "blind"
        local = trial and not cfg["blind"].get("model")
        if not local and not src["models"]:
            return False
        model = "qwen" if blind else rule["model"]
        if not blind and not local and model != cfg["blind"].get("model"):
            return False
        if (
            not local
            and model == "qwen"
            and (blind or src["images"])
            and (not self.probed or self.clock() - self.probed > 6 * 3600)
        ):
            cfg["probe"] = await self._probe()
        if blind and not cfg["probe"].get("available"):
            self.probed = 0
            raise RelayAIError("Qwen 不可用，稍后重试，不计入盲测。")
        fallback = bool(
            not local
            and rule
            and model == "qwen"
            and rule["gpt_images"]
            and cfg["probe"].get("available")
            and cfg["probe"].get("vision") is False
            and not self.ai.vision_ready
        )
        vision = src["images"] and (model == "gpt" or self.ai.vision_ready or fallback)
        groups, anchors = await asyncio.to_thread(
            self._groups,
            gid,
            rule,
            mode,
            vision or local,
            fallback and vision,
            blind and cfg["blind"].get("history_source") == gid,
        )
        if not groups:
            return False
        if fallback and vision:
            # This opt-in covers only standalone pictures, never mixed conversations.
            pictures = [g for g in groups if all(_image(r) and not _body(r).strip() for r in g)]
            if pictures:
                groups = pictures
                model = "gpt"
            else:
                groups = [g for g in groups if all(not _image(r) for r in g)]
                vision = False
                if not groups:
                    return False
        keys = [r["id"] for g in groups for r in g]
        rule_id = rule["id"] if rule else ""
        if local:
            with self.db.transaction() as c:
                current = config(c, self.s)
                require(
                    active(c, self.s, current, gid, rev=src["rev"]) and current["rules"].get(rule_id) == rule,
                    "规则授权发生变化。",
                )
                self._record(
                    c,
                    gid,
                    rule_id,
                    keys,
                    dict(
                        ids=[r["id"] for r in groups[0]],
                        score=None,
                        reason="本地规则命中，未调用模型",
                        lane=rule.get("lane", "fun"),
                    ),
                    "trial",
                )
            return True

        def guard():
            return self._allowed(gid, src["rev"], rule, mode, keys)

        if not guard():
            return False
        lane = "blind" if blind else rule.get("lane", "fun")
        pair = []
        compare = {} if blind else None
        for chosen in ["qwen", "gpt"] if blind else [model]:
            try:
                # Count usage and enforce hard limits even in a silent trial. Never enqueue a quota DM.
                silent = PREVIEW.set(blind or trial)
                try:
                    pick = await self.ai.pick(
                        chosen,
                        groups,
                        rule["standard"] if rule else "",
                        vision,
                        guard,
                        compare=compare,
                        lane=lane,
                    )
                finally:
                    PREVIEW.reset(silent)
            except RelayAIError as exc:
                if guard() and "正忙" not in str(exc):
                    with self.db.transaction() as c:
                        self._record(c, gid, rule_id, keys, None, chosen + "_error")
                raise
            if not guard():
                return False
            if pick.get("reason") == "没有可安全筛选的材料":
                with self.db.transaction() as c:
                    self._record(c, gid, rule_id, keys, None, "skipped")
                return False
            require(len(pick["ids"]) <= 1 and set(pick["ids"]) <= set(keys), "模型返回的素材编号无效。")
            pair.append(dict(pick, model=chosen, lane=lane))

        # Neither model sees any surrounding conversation. Only look up a screenshot
        # after selection, once per ID even if both blind candidates chose it.
        by_id = {r["id"]: r for g in groups for r in g}
        attached = {}
        for pick in pair:
            if not pick["ids"]:
                continue
            key = pick["ids"][0]
            item = by_id[key]
            art = pick.get("category") == "插画"
            needs = pick.get("category") == "上下文截图" or (not blind and item.get("context_required"))
            if (
                (not blind and art != (lane == "art"))
                or ((art or needs) and (item["kind"] != "image" or not vision))
                or (art and needs)
                or (not trial and not blind and (pick["score"] < rule["threshold"] or key not in anchors))
            ):
                pick.update(ids=[], score=0, category="跳过", reason="不推荐")
                continue
            if needs:
                if key not in attached:
                    context = await related(self.capture, item, guard, rule=rule)
                    if not guard():
                        return False
                    attached[key] = await asyncio.to_thread(self.cache.attach_context, item, context)
                if not attached[key]:
                    pick.update(ids=[], score=0, category="跳过", reason="缺少可靠上下文")
                else:
                    pick.update(category="上下文截图", reason="需要上下文")
        with self.db.transaction() as c:
            current = config(c, self.s)
            if not guard():
                return False
            if blind:
                count = c.execute("SELECT count(*) FROM relay_trials WHERE scope=?", (self.key,)).fetchone()[
                    0
                ]
                if count >= 20:
                    return False
                if secrets.randbits(1):
                    pair.reverse()
                c.execute(
                    "INSERT INTO relay_trials(scope,id,gid,at,candidates,first,second) VALUES(?,?,?,?,?,?,?)",
                    (self.key, ident(), gid, self.clock(), packed(keys), packed(pair[0]), packed(pair[1])),
                )
                current["blind"]["report"] = f"已生成 {count + 1}/20 组同输入对比，请在管理页投票。"
                save(c, self.s, current)
                return True
            pick = pair[0]
            status = "trial" if trial else "skipped"
            if pick["ids"] and not anchors.intersection(pick["ids"]):
                self._record(c, gid, rule_id, keys, None, "skipped")
                return True
            if pick["ids"] and not trial and pick["score"] >= rule["threshold"]:
                selected = material(c, self.s, self.cache, pick["ids"], automatic=True)
                # Respect the configured minimum delay even if a batch spans several messages.
                if all(self.clock() - r["at"] >= rule["delay"] for r in selected):
                    dispatched = enqueue(
                        c, self.s, self.db, current, selected, rule["targets"], self.clock(), rule=rule
                    )
                    status = "queued" if dispatched else "skipped"
            self._record(c, gid, rule_id, keys, pick if pick["ids"] else None, status)
            return True

    async def _job(self, job, cfg):
        params = json.loads(job["params"])
        if job["action"] == "probe":
            return (await self._probe())["detail"]
        if job["action"] == "backfill":
            gid = int(params["gid"])
            require((self.source(gid) or {}).get("rev") == params["rev"], "采集权限已变化。")
            return await self.capture.backfill(gid, params["count"])
        rule = cfg["rules"].get(params["id"])
        require(rule and rule["rev"] == params["rev"], "规则已变化。")
        require(
            not cfg["blind"].get("model") or rule["model"] == cfg["blind"]["model"], "请选择已启用的模型。"
        )
        hits = 0
        for gid in rule["sources"]:
            if src := self.source(gid):
                hits += int(await self._screen(gid, src, cfg, rule=rule, mode="trial"))
        return (
            f"已试跑 {hits} 批候选，请查看 AI 精选。未发送消息。"
            if hits
            else "暂无符合条件且已获授权的素材。"
        )

    async def tick(self):
        now = self.clock()
        with closing(self.db.connect()) as c:
            cfg = config(c, self.s)
            job = c.execute(
                "SELECT * FROM relay_requests WHERE scope=? AND status='queued' ORDER BY at LIMIT 1",
                (self.key,),
            ).fetchone()
            blind_count = c.execute(
                "SELECT count(*) FROM relay_trials WHERE scope=?", (self.key,)
            ).fetchone()[0]
        if now >= self.next_cleanup:
            await asyncio.to_thread(self.cleanup)
            self.next_cleanup = now + 60
        if job:
            with self.db.transaction() as c:
                if not c.execute(
                    "UPDATE relay_requests SET status='running' WHERE op=? AND scope=? AND status='queued'",
                    (job["op"], self.key),
                ).rowcount:
                    return
            try:
                message, status = await self._job(job, cfg), "done"
            except (ProfileError, RelayAIError) as exc:
                message, status = str(exc), "failed"
            except Exception:
                message, status = "处理失败，请检查模型或群连接。", "failed"
            with self.db.transaction() as c:
                c.execute(
                    "UPDATE relay_requests SET status=?,message=? WHERE op=? AND scope=?",
                    (status, message, job["op"], self.key),
                )
            return
        if now < self.blocked_until:
            return
        blind = cfg["blind"].get("running") and blind_count < 20
        if blind:
            work = [
                (g, None)
                for g, src in cfg["sources"].items()
                if src["enabled"] and src["models"] and cfg["blind"].get("history_source", g) == g
            ]
        else:
            work = [
                (gid, r)
                for r in cfg["rules"].values()
                if r["enabled"] and in_hours(r, now)
                for gid in r["sources"]
                if cfg["blind"].get("model") == r["model"]
            ]
        for n in range(len(work)):
            i = (self.cursor + n) % len(work)
            gid, rule = work[i]
            src = self.source(gid)
            if not src:
                continue
            try:
                if await self._screen(gid, src, cfg, rule=rule, mode="blind" if blind else "auto"):
                    self.cursor = i + 1
                    return
            except (ProfileError, RelayAIError) as exc:
                self.cursor = i + 1
                self.blocked_until = now + 60
                if blind:
                    self._report(str(exc))
                return

    def cleanup(self):
        now = self.clock()
        with self.db.transaction() as c:
            for table, age in (
                ("relay_requests", WEEK),
                ("relay_decisions", 3 * 86400),
                ("relay_deliveries", WEEK),
            ):
                c.execute(f"DELETE FROM {table} WHERE scope=? AND at<=?", (self.key, now - age))
            for row in c.execute(
                "SELECT * FROM relay_trials WHERE scope=? AND vote=''", (self.key,)
            ).fetchall():
                try:
                    _comparison(c, self.s, self.cache, row)
                except ProfileError:
                    c.execute("DELETE FROM relay_trials WHERE scope=? AND id=?", (self.key, row["id"]))

    async def run(self):
        with self.db.transaction() as c:
            c.execute(
                "UPDATE relay_requests SET status='failed',message='服务重启，请核实后再操作。' "
                "WHERE scope=? AND status='running'",
                (self.key,),
            )
        while True:
            try:
                await self.tick()
            except Exception as exc:
                logger.warning("Relay cycle failed (%s)", type(exc).__name__)
                self.blocked_until = self.clock() + 60
            await asyncio.sleep(5)
