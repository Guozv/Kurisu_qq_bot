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
from .relay_art import accepts_art_item, art_intake_only, model_lane
from . import relay_models
from .relay_ai import RelayAI, RelayAIError, _skip
from .relay_capture import RelayCapture
from .relay_context import related
from .relay_decisions import MODEL_SKIPS, record_details
from .relay_delivery import WEEK, active, available, enqueue, material
from .relay_pipeline import RelayPipelineV2
from .relay_state import config, ident, image_ocr_required, in_hours, migrate_scoring, require, save, targets
from .relay_pool import pool
from .relay_topics import cluster, eligible
from .relay_v2 import ART, FUN, display_category, is_portrait, review_status_for

logger = logging.getLogger(__name__)
_PRECHECK_CODES = ("precheck", "privacy", "media", "input_limit")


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


def _eligible(rows, rule, *, trial, vision, used, now, anchors, filtered):
    relevant = []
    for row in rows:
        if not eligible(row) or ((row["historical"] or row.get("legacy_material")) and not trial):
            continue
        if rule:
            if not trial and (row["at"] < rule["since"] or not in_hours(rule, row["at"])):
                continue
            if (rule["include"] and row["uid"] not in rule["include"]) or row["uid"] in rule["exclude"]:
                filtered[row["id"]] = "sender"
                continue
            if (rule["kinds"] and row["kind"] not in rule["kinds"]) or (
                rule.get("lane") == "art" and not accepts_art_item(rule, row)
            ):
                filtered[row["id"]] = "kind"
                continue
            if any(w.casefold() in _body(row) for w in rule["blocked"]):
                filtered[row["id"]] = "blocked"
                continue
        if not vision and _image(row):
            filtered[row["id"]] = "vision"
            continue
        relevant.append(row)
    repeats = Counter(r["fingerprint"] for r in relevant)
    seen = {r["fingerprint"] for r in relevant if r["id"] in used}
    unique = []
    for r in relevant:
        if r["id"] in used:
            continue
        if r["fingerprint"] in seen:
            filtered[r["id"]] = "repost"
            continue
        seen.add(r["fingerprint"])
        unique.append(r)
    for group in cluster(unique):
        if not trial and group[-1]["at"] > now - (rule["delay"] if rule else 30):
            continue
        triggers = {r["id"] for r in group if _triggers(rule, [r], repeats)}
        if not triggers:
            filtered.update({r["id"]: "trigger" for r in group})
            continue
        anchors.update(triggers)
        yield group


class RelayRuntime(RelayStore):
    def __init__(self, app, *, clock=time.time):
        super().__init__(app.settings, app.db, clock=clock)
        self.app = app
        self.v2 = RelayPipelineV2(self)
        self.capture = RelayCapture(
            app,
            self.cache,
            self.source,
            intake_policy=self.v2.intake_policy,
            compression_policy=self.compression_policy,
            prescreen_policy=self._prescreen_policy,
            prescreen=self._prescreen,
            prescreen_wait=self._prescreen_wait,
            prescreen_turn=self.v2.review_turns,
            on_saved=self._on_item_saved,
            on_paused_saved=self.v2.mark_backfill_pending,
        )
        self.ai = RelayAI(app, self.cache)
        self.next_cleanup = self.blocked_until = self.next_probe = 0
        self.probe_backoff = 30
        # Do not reconsider material captured before this classifier was introduced.
        # A normal restart must not advance this boundary or reset the owner's rules.
        with self.db.transaction() as c:
            migrate_scoring(c, self.s, now=self.clock())
            c.execute(
                "INSERT OR IGNORE INTO state(namespace,key,value) VALUES('relay_cutover',?,?)",
                (self.key, packed(self.clock())),
            )
            self._auto_since = float(
                c.execute(
                    "SELECT value FROM state WHERE namespace='relay_cutover' AND key=?", (self.key,)
                ).fetchone()[0]
            )
        self.cursor = 0
        self.review_cursor = self.review_after = 0
        self._first_pick = None
        # Release any expired leases left over from a prior process crash/restart.
        self.cache.recover_stale_leases()

    def _prescreen_policy(self, gid, revision, historical):
        """Keep a paused Qwen source pending without sending images anywhere."""
        if not self.cache.owner or str(self.s.owner_qq) != self.cache.owner:
            return None
        with closing(self.db.connect()) as c:
            cfg = config(c, self.s)
            v2 = self.v2._v2(cfg)
            if not v2["enabled"] or not active(c, self.s, cfg, gid, rev=revision):
                return None
        source = cfg["sources"][str(gid)]
        model = v2["source_intake_models"].get(str(gid), v2["intake_model"])
        if not (source["models"] and source["images"]) or model not in ("qwen", "paused"):
            return None
        if (model == "paused" or cfg["blind"].get("running") or v2["paused"]
                or v2["intake_paused"] or (historical and v2["history_paused"])):
            return "paused"
        return "qwen"

    def _prescreen_wait(self):
        from .relay_precheck import busy

        return busy(self)

    async def _prescreen(self, item, images, allowed):
        from .relay_precheck import screen

        return await screen(self, item, images, allowed)

    def _on_item_saved(self, _gid: str, *, historical: bool = False) -> None:
        self.v2.notify_intake()

    def _report(self, message, *, retry_at=0):
        with self.db.transaction() as c:
            cfg = config(c, self.s)
            blind = cfg["blind"]
            if blind.get("running") and (
                blind.get("report") != message or blind.get("retry_at", 0) != retry_at
            ):
                blind.update(report=message, retry_at=retry_at)
                save(c, self.s, cfg)

    def _allowed(self, gid, rev, rule, mode, keys):
        try:
            with closing(self.db.connect()) as c:
                cfg = config(c, self.s)
                if not active(c, self.s, cfg, gid, rev=rev) or not cfg["sources"][gid]["models"]:
                    return False
                if mode == "blind":
                    if not cfg["blind"].get("running") or cfg["blind"].get("history_source", gid) != gid:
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
        if mode == "blind":
            with closing(self.db.connect()) as c:
                ready, _, _ = pool(c, self.s, self.cache, gid, now, history=blind_history, vision=vision)
            # Never pair a previously failing sample with a new sample ahead of other new material.
            return [[r] for r in ready[:2]], {r["id"] for r in ready[:2]}
        since = 0 if mode != "auto" else max(rule["since"], self._auto_since, now - 900 - rule["delay"])
        rows, _ = self.cache.list(int(gid), limit=500, since=since)
        used = set()
        with closing(self.db.connect()) as c:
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
        groups, anchors, filtered = [], set(), {}
        for g in _eligible(
            rows,
            rule,
            trial=trial,
            vision=vision,
            used=used,
            now=now,
            anchors=anchors,
            filtered=filtered,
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
            if len(groups) == 4:
                break
        if filtered and not trial:
            # Keep reviewed rows in the repeat count but never give them a new
            # prefilter verdict while the vision service is being probed.
            fresh = filtered.keys() - previously_filtered - used
            if fresh:
                with self.db.transaction() as c:
                    for code in sorted({filtered[k] for k in fresh}):
                        keys = [k for k in fresh if filtered[k] == code]
                        self._record(c, gid, rule["id"], keys, None, "prefiltered", rule=rule, code=code)
        return groups, anchors

    async def _probe(self):
        outcome = await self.ai.probe()
        now = self.clock()
        if outcome["available"]:
            self.next_probe = now + 6 * 3600
            self.probe_backoff = 30
        else:
            # Foreground startup probes can briefly occupy Qwen. An inconclusive
            # check is not a verified text-only result and cannot permit fallback.
            self.next_probe = max(now + self.probe_backoff, outcome.get("retry_at", 0))
            self.probe_backoff = min(300, self.probe_backoff * 2)
            outcome = dict(outcome, retry_at=self.next_probe)
        with self.db.transaction() as c:
            cfg = config(c, self.s)
            cfg["probe"] = dict(outcome, at=now)
            save(c, self.s, cfg)
        return outcome

    def _record(self, c, gid, rule_id, keys, pick, status, *, rule=None, code=None, model="", score=None):
        identifier = ident()
        c.execute(
            "INSERT INTO relay_decisions VALUES(?,?,?,?,?,?,?,?)",
            (
                self.key,
                identifier,
                gid,
                self.clock(),
                rule_id,
                packed(keys),
                packed(pick) if pick else "",
                status,
            ),
        )

        if rule and code and status != "trial":
            record_details(c, self.key, identifier, rule, code, model, score)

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
            and (self.clock() >= self.next_probe or (cfg["probe"].get("vision") and not self.ai.vision_ready))
        ):
            cfg["probe"] = await self._probe()
        if blind and not cfg["probe"].get("available"):
            raise RelayAIError(
                cfg["probe"].get("detail") or "Qwen 不可用，稍后重试，不计入盲测。",
                deferred=True,
                retry_at=cfg["probe"].get("retry_at", 0),
            )
        fallback = bool(
            not local
            and rule
            and model == "qwen"
            and rule["gpt_images"]
            and rule.get("image_ocr", True) is True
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
        if blind:
            self._report("正在用同一批候选生成两份结果，不会发群。")
        lane = "blind" if blind else rule.get("lane", "fun")
        pair = []
        projected = keys
        rejected_groups = {}
        compare = {} if blind else None
        # A busy GPT slot must not cause the same pictures to be sent to Qwen every
        # five seconds. Keep just the validated verdict and projection hash briefly.
        batch = (gid, src["rev"], tuple(keys), vision)
        if blind and self._first_pick:
            previous, until, verdict, digest = self._first_pick
            if previous == batch and until > self.clock():
                pair.append(verdict)
                compare["projection"] = digest
            else:
                self._first_pick = None
        for chosen in ["qwen", "gpt"][len(pair) :] if blind else [model]:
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
                        lane=lane if blind else model_lane(rule),
                        image_ocr=blind or rule.get("image_ocr", True) is not False,
                    )
                finally:
                    PREVIEW.reset(silent)
            except RelayAIError as exc:
                if blind and chosen == "gpt" and not exc.deferred:
                    self._first_pick = None
                if not trial and guard() and not exc.deferred:
                    with self.db.transaction() as c:
                        self._record(
                            c,
                            gid,
                            rule_id,
                            keys,
                            None,
                            chosen + "_error",
                            rule=rule,
                            code="model_error",
                            model=chosen,
                        )
                raise
            if not guard():
                return False
            # Only automatic runs use per-item screening diagnostics. Never store
            # internal IDs in a pick or blind ballot, or change the guard's keys.
            detailed = mode == "auto" and "_screened" in pick
            screened = pick.pop("_screened", None)
            rejected = pick.pop("_rejected", {})
            if detailed:
                require(
                    isinstance(screened, list)
                    and all(key in keys for key in screened)
                    and len(set(screened)) == len(screened)
                    and isinstance(rejected, dict)
                    and all(
                        key in keys and key not in screened and why in _PRECHECK_CODES
                        for key, why in rejected.items()
                    ),
                    "本次送模素材已发生变化。",
                )
                projected = screened
                for key, why in rejected.items():
                    rejected_groups.setdefault(why, []).append(key)
            elif pick.get("reason") == "没有可安全筛选的材料":
                if not trial:
                    code = pick.get("skip_code")
                    if code not in _PRECHECK_CODES:
                        code = "precheck"
                    with self.db.transaction() as c:
                        self._record(c, gid, rule_id, keys, None, "skipped", rule=rule, code=code)
                return False
            if blind:
                projected = compare.get("ids", keys)
                require(projected and set(projected) <= set(keys), "本次送模素材已发生变化。")
            require(
                isinstance(pick.get("ids"), list)
                and len(pick["ids"]) <= 1
                and all(key in projected for key in pick["ids"]),
                "模型返回的素材编号无效。",
            )
            pair.append(dict(pick, model=chosen, lane=lane))
            if blind and chosen == "qwen" and compare.get("projection"):
                self._first_pick = (batch, self.clock() + 120, pair[0], compare["projection"])
        if blind:
            self._first_pick = None

        # Neither model sees any surrounding conversation. Only look up a screenshot
        # after selection, once per ID even if both blind candidates chose it.
        by_id = {r["id"]: r for g in groups for r in g}
        attached = {}
        # The validated score is for diagnostics only. A veto still clears the sendable ID.
        score = None
        code = "model_skip"
        for pick in pair:
            if not pick["ids"]:
                pick.update(category="", context_required=False, review_status=pick.get("review_status") or "skipped")
                if not blind:
                    why = pick.get("skip_code")
                    code = why if isinstance(why, str) and why in MODEL_SKIPS else "model_skip"
                    if code == "category_mismatch":
                        score = pick.get("reported_score")
                continue
            score = pick["score"]
            key = pick["ids"][0]
            item = by_id[key]
            raw_category = pick.get("category", "")
            category = display_category(raw_category)
            art = category == ART
            portrait = is_portrait(pick)
            needs = bool(pick.get("context_required") or raw_category == "上下文截图"
                         or (not blind and item.get("context_required")))
            status = review_status_for(pick)
            if (
                status or pick.get("is_reaction") or category not in (FUN, ART)
                or (not blind and art != (lane == "art"))
                or (needs and (item["kind"] != "image" or not vision))
                or (art and (not vision or not accepts_art_item(rule or {}, item)))
                or (portrait and (not art or blind or rule.get("art_portraits") is not True))
                or (art and needs)
            ):
                code = "category_mismatch"
                pick.update(_skip(pending=status == "pending", portrait=portrait,
                                  reaction=bool(pick.get("is_reaction"))))
                continue
            pick.update(category=category, context_required=needs, is_portrait=portrait,
                        is_reaction=False, review_status="")
            if mode == "auto" and (score < rule["threshold"] or key not in anchors):
                code = "below_threshold" if key in anchors else "trigger"
                pick.update(_skip())
                continue
            if needs:
                if rule and not rule.get("context_enabled", True):
                    code = "missing_context"
                    pick.update(_skip("未启用关联讨论"))
                    continue
                if key not in attached:
                    context = await related(self.capture, item, guard, rule=rule)
                    if not guard():
                        return False
                    attached[key] = await asyncio.to_thread(self.cache.attach_context, item, context)
                if not attached[key]:
                    code = "missing_context"
                    pick.update(_skip("缺少可靠上下文"))
                else:
                    pick.update(context_required=True, reason="需要上下文")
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
                # Only materials seen by both models belong on the ballot. Leave a
                # budget-trimmed candidate available to be screened on its own.
                if compare.get("images_omitted"):
                    for side in pair:
                        side["images_omitted"] = True
                if secrets.randbits(1):
                    pair.reverse()
                c.execute(
                    "INSERT INTO relay_trials(scope,id,gid,at,candidates,first,second) VALUES(?,?,?,?,?,?,?)",
                    (
                        self.key,
                        ident(),
                        gid,
                        self.clock(),
                        packed(projected),
                        packed(pair[0]),
                        packed(pair[1]),
                    ),
                )
                current["blind"].update(
                    retry_at=0, report=f"已生成 {count + 1}/20 组同输入对比，请在管理页投票。"
                )
                save(c, self.s, current)
                return True
            # A batch budget can defer whole candidates. Leave them unconsumed
            # so they can be considered when the next batch has room.
            for why, rejected_keys in rejected_groups.items():
                self._record(c, gid, rule_id, rejected_keys, None, "skipped", rule=rule, code=why)
            if not projected:
                return False
            pick = pair[0]
            status = "trial" if trial else "skipped"
            allows_selection = getattr(self.cache, "allows_selection", None)
            if pick["ids"] and allows_selection and not allows_selection(pick["ids"][0], rule):
                code = "category_mismatch"
                pick.update(_skip())
            if pick["ids"] and not trial:
                selected = material(c, self.s, self.cache, pick["ids"], automatic=True)
                # Revalidate against the same material immediately before queueing.
                if any(self.clock() - r["at"] < rule["delay"] for r in selected):
                    return False
                skips = set()
                dispatched = enqueue(
                    c,
                    self.s,
                    self.db,
                    current,
                    selected,
                    rule["targets"],
                    self.clock(),
                    rule=rule,
                    skipped=skips,
                )
                if dispatched:
                    status = "queued"
                    code = "partial" if skips else "queued"
                else:
                    code = next(iter(skips)) if len(skips) == 1 else "target_filtered"
            self._record(
                c,
                gid,
                rule_id,
                projected,
                pick if pick["ids"] else None,
                status,
                rule=rule,
                code=code,
                model=model,
                score=score,
            )
            return True

    async def _job(self, job, cfg):
        params = json.loads(job["params"])
        if job["action"] == "probe" or (job["action"] == "queue_control" and params.get("action") == "probe"):
            outcome = await self._probe()
            if outcome.get("available"):
                self.v2._record_qwen_success(self.v2._v2(cfg), stage="probe")
            self.v2.notify_all()
            return outcome["detail"]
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

    @staticmethod
    def _review_policy(cfg, gid):
        return image_ocr_required(cfg, gid)

    async def _review_library(self, cfg):
        """One low-priority batch, independent of relay decisions and delivery."""
        now = self.clock()
        if (now < self.review_after or cfg["blind"].get("running") or cfg["blind"].get("model") != "qwen"
                or self.v2._background_wait()):
            return
        sources = [gid for gid, src in cfg["sources"].items() if src["enabled"] and src["models"]]
        for offset in range(len(sources)):
            position = (self.review_cursor + offset) % len(sources)
            gid = sources[position]
            src = cfg["sources"][gid]
            rev = src["rev"]
            ocr = self._review_policy(cfg, gid)
            if not self.source(gid):
                continue
            if src["images"] and not self.ai.vision_ready and now >= self.next_probe:
                await self._probe()
            images = src["images"] and self.ai.vision_ready
            rows = await asyncio.to_thread(
                self.cache.pending_reviews,
                gid,
                images=images,
                before=now - 5,
                retry_before=now - 600,
                limit=self.v2._background_limit(4),
            )
            if not rows:
                continue
            self.review_cursor = position + 1

            await self._review_batch(gid, rev, ocr, images, rows)
            return

    async def _review_batch(self, gid, rev, ocr, images, rows):
        def policy(items):
            with closing(self.db.connect()) as c:
                current = config(c, self.s)
                if (
                    current["blind"].get("running")
                    or current["blind"].get("model") != "qwen"
                    or not active(c, self.s, current, gid, rev=rev)
                    or self._review_policy(current, gid) != ocr
                ):
                    return False
                source = current["sources"][gid]
                return source["models"] and all(
                    (not _image(row) or (images and source["images"] and self.ai.vision_ready))
                    and available(c, self.s, gid, row["uid"])
                    for row in items
                )

        def unavailable(row, reason):
            self.cache.save_review(
                row,
                dict(
                    status="unavailable",
                    at=self.clock(),
                    views=0,
                    score=None,
                    category="",
                    reason=reason,
                ),
                lambda: policy([]),
            )

        batch = []
        for row in rows:
            if not policy([row]):
                unavailable(row, "成员或来源限制")
            elif eligible(row):
                batch.append(row)
            else:
                unavailable(row, "素材不完整")
        if not batch:
            return

        def allowed():
            return policy(batch) and all(self.cache.get(r["id"]) == r for r in batch)

        if not allowed():
            return
        try:
            revision = batch[0].get("model_revision", 0)
            batch = [row for row in batch if row.get("model_revision", 0) == revision]
            with relay_models.source("review", batch[0]):
                scores, rejected = await self.ai.review(batch, allowed, image_ocr=ocr)
        except RelayAIError as exc:
            if exc.deferred:
                self.review_after = max(self.clock() + 5, exc.retry_at)
            elif allowed():
                # A malformed multi-item answer cannot block the rest of the queue.
                for row in batch:
                    unavailable(row, "模型暂不可用")
            return
        if not allowed():
            return
        for row in batch:
            key = row["id"]
            if key in scores:
                saved = self.cache.save_review(row, scores[key], lambda row=row: policy([row]))
                if saved and scores[key].get("is_reaction"):
                    self.cache.archive_reaction_item(key, reason="reaction")
            elif key in rejected:
                unavailable(
                    row,
                    {
                        "privacy": "本地隐私检查",
                        "input_limit": "超出输入预算",
                        "media": "图片无法读取",
                    }.get(rejected[key], "本地检查未通过"),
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
        if self._first_pick and (not cfg["blind"].get("running") or now >= self._first_pick[1]):
            self._first_pick = None
        if now < self.blocked_until:
            return
        if cfg.get("v2", {}).get("enabled") and not cfg["blind"].get("running"):
            try:
                await self.v2.tick()
            except Exception as exc:
                logger.warning("Relay V2 pipeline tick deferred (%s)", type(exc).__name__)
                self.blocked_until = self.clock() + 30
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
                if r["enabled"] and not art_intake_only(r) and in_hours(r, now)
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
                # Wait from the actual end of the call. Busy and preflight deferrals
                # do not consume a candidate or put the whole pool on a minute-long hold.
                if blind:
                    delay = 5 if isinstance(exc, RelayAIError) else 30
                    self.blocked_until = max(self.clock() + delay, getattr(exc, "retry_at", 0))
                    self._report(str(exc), retry_at=self.blocked_until)
                else:
                    self.blocked_until = self.clock() + 60
                return

        try:
            await self._review_library(cfg)
        except Exception as exc:
            # Review failures must never pause the elected live relay or a blind comparison.
            logger.warning("Library review deferred (%s)", type(exc).__name__)
            self.review_after = self.clock() + 30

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

    async def _run_housekeeping(self):
        """Handle queued admin requests, cleanup, config wakeups, and V1 fallback loop."""
        last_v2_ver = None
        while not self.v2.stopping:
            try:
                now = self.clock()
                with closing(self.db.connect()) as c:
                    cfg = config(c, self.s)
                    job = c.execute(
                        "SELECT * FROM relay_requests WHERE scope=? AND status='queued' ORDER BY at LIMIT 1",
                        (self.key,),
                    ).fetchone()
                v2_cfg = cfg.get("v2") or {}
                v2_sig = (
                    bool(v2_cfg.get("enabled")),
                    int(v2_cfg.get("config_version", 1)),
                    int(v2_cfg.get("intake_config_version", 1)),
                    int(v2_cfg.get("outbound_config_version", 1)),
                    str(v2_cfg.get("intake_model", "qwen")),
                    tuple(sorted((v2_cfg.get("source_intake_models") or {}).items())),
                    tuple(sorted((g, bool(s.get("enabled")), bool(s.get("models"))) for g, s in cfg["sources"].items())),
                    bool(v2_cfg.get("paused")),
                    bool(v2_cfg.get("intake_paused")),
                    bool(v2_cfg.get("outbound_paused")),
                    bool(v2_cfg.get("history_paused")),
                )
                if v2_sig != last_v2_ver:
                    if v2_sig[0] and (last_v2_ver is None or not last_v2_ver[0]):
                        await asyncio.to_thread(self.v2.startup_sync, cfg, max_batches=1)
                    last_v2_ver = v2_sig
                    self.v2.notify_all()
                if now >= self.next_cleanup:
                    await asyncio.to_thread(self.cleanup)
                    self.next_cleanup = now + 60
                if job:
                    with self.db.transaction() as c:
                        if c.execute(
                            "UPDATE relay_requests SET status='running' WHERE op=? AND scope=? AND status='queued'",
                            (job["op"], self.key),
                        ).rowcount:
                            claimed = True
                        else:
                            claimed = False
                    if claimed:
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
                        self.v2.notify_all()
                        continue
                # When V2 is disabled or blind trial is running, run legacy V1 tick cadence.
                if not v2_cfg.get("enabled") or cfg["blind"].get("running"):
                    await self.tick()
            except Exception as exc:
                logger.warning("Relay cycle failed (%s)", type(exc).__name__)
                self.blocked_until = self.clock() + 60
            await asyncio.sleep(5)

    async def run(self):
        with self.db.transaction() as c:
            c.execute(
                "UPDATE relay_requests SET status='failed',message='服务重启，请核实后再操作。' "
                "WHERE scope=? AND status='running'",
                (self.key,),
            )
        self.v2.stopping = False
        self.v2.stop_event.clear()
        try:
            await asyncio.to_thread(self.v2.startup_sync, max_batches=1)
        except Exception as exc:
            logger.warning("Relay V2.1 startup sync deferred (%s)", type(exc).__name__)
        try:
            async with asyncio.TaskGroup() as tg:
                tg.create_task(self._run_housekeeping())
                tg.create_task(self.v2.intake_worker())
                tg.create_task(self.v2.outbound_worker())
                tg.create_task(self.v2.delivery_worker())
        finally:
            self.v2.request_stop()
