"""Schedule new captures, startup migration and resumed-source backfills."""

from __future__ import annotations

import json
import logging
from contextlib import closing

from ..relay_state import config
from ..relay_v2 import effective_intake_model

logger = logging.getLogger(__name__)


class CollectionStage:
    def intake_policy(self, gid: str) -> dict:
        """Called by RelayCapture when persisting a new item to decide atomic intake enqueue."""
        with closing(self.rt.db.connect()) as c:
            cfg = config(c, self.rt.s)
        v2 = self._v2(cfg)
        if not v2.get("enabled"):
            return {"enqueue": False, "paused": False}
        src = cfg["sources"].get(str(gid))
        if not src or not src.get("enabled") or not src.get("models"):
            return {"enqueue": False, "paused": False}
        model = effective_intake_model(v2, str(gid))
        if model not in ("qwen", "gpt"):
            return {"enqueue": False, "paused": True}
        return {"enqueue": True, "paused": False, "model": model, "config_version": int(v2.get("intake_config_version", v2.get("config_version", 1)))}

    def mark_backfill_pending(self, gid: str) -> None:
        """Scene B fix: persist a versioned backfill marker after a paused-policy capture commits.

        If the source resumed and finished scanning between `intake_policy()` and
        `cache.save()`, bumping the marker generation guarantees the next worker pass
        discovers and scores the item (and wakes immediately if already active).
        If the source is still paused, the marker sits silently until resume.
        If source consent was revoked, no marker is written.
        """
        from ..relay import _bump_backfill_generations

        g = str(gid)
        should_wake = False
        with self.rt.db.transaction() as c:
            cfg = config(c, self.rt.s)
            v2 = self._v2(cfg)
            src = cfg["sources"].get(g)
            if not v2.get("enabled") or not src or not src.get("enabled") or not src.get("models"):
                return
            _bump_backfill_generations(c, self.key, [g])
            should_wake = (
                not v2.get("paused")
                and not v2.get("intake_paused")
                and effective_intake_model(v2, g) in ("qwen", "gpt")
            )
        if should_wake:
            self.notify_intake()

    def _active_intake_sources(self, cfg: dict, v2: dict) -> list[str]:
        return [
            gid for gid, src in cfg["sources"].items()
            if src["enabled"] and src["models"] and effective_intake_model(v2, gid) != "paused"
        ]

    def _active_outbound_sources(self, cfg: dict) -> list[str]:
        return [
            gid for gid, src in cfg["sources"].items()
            if src["enabled"] and src["models"]
        ]

    def _consume_persisted_backfill(self, cfg: dict, v2: dict) -> int:
        """P1-1 / Scene A: Seed any source gids persisted in `relay_backfill_v2`.

        Uses per-gid monotonic generations (with backwards-compatible legacy list read).
        After scanning, deletes ONLY entries whose generation still matches the snapshot
        we scanned, so a concurrent second resume on the SAME group is never lost.
        """
        from ..relay import _parse_backfill_markers

        markers = _parse_backfill_markers(self.rt.db.get_state("relay_backfill_v2", self.key, {}))
        if not markers:
            return 0
        ready_snapshot = {
            g: gen for g, gen in markers.items()
            if g in cfg["sources"]
            and cfg["sources"][g]["enabled"]
            and cfg["sources"][g]["models"]
            and effective_intake_model(v2, g) != "paused"
        }
        if not ready_snapshot:
            return 0
        ready_gids = sorted(ready_snapshot)
        seeded = 0
        after_at, after_id = 0.0, ""
        while True:
            n, after_at, after_id, has_more = self.cache.seed_untracked_batch(
                ready_gids,
                model=v2["intake_model"],
                config_version=int(v2.get("intake_config_version", v2.get("config_version", 1))),
                limit=200,
                after_at=after_at,
                after_id=after_id,
            )
            seeded += n
            if not has_more:
                break
        # Atomically clear ONLY gids whose generation did NOT advance during our scan!
        with self.rt.db.transaction() as c:
            row = c.execute(
                "SELECT value FROM state WHERE namespace='relay_backfill_v2' AND key=?",
                (self.key,),
            ).fetchone()
            current = _parse_backfill_markers(json.loads(row[0]) if row and row[0] else {})
            for g, scanned_gen in ready_snapshot.items():
                if current.get(g) == scanned_gen:
                    current.pop(g, None)
            if current:
                c.execute(
                    "INSERT INTO state(namespace,key,value) VALUES('relay_backfill_v2',?,?) "
                    "ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value",
                    (self.key, json.dumps(current, ensure_ascii=False, sort_keys=True)),
                )
            else:
                c.execute(
                    "DELETE FROM state WHERE namespace='relay_backfill_v2' AND key=?",
                    (self.key,),
                )
        return seeded

    def _detect_resumed_sources(self, cfg: dict, v2: dict) -> list[str]:
        """Track per-source pause->active transitions and queue targeted backfill (P1-4)."""
        current: dict[str, str] = {}
        resumed: list[str] = []
        for gid, src in cfg["sources"].items():
            eff = effective_intake_model(v2, gid) if (src["enabled"] and src["models"]) else "paused"
            current[gid] = eff
            if gid in self._last_active_intake:
                prev = self._last_active_intake[gid]
                if prev == "paused" and eff in ("qwen", "gpt"):
                    resumed.append(gid)
            elif self._startup_synced and eff in ("qwen", "gpt"):
                resumed.append(gid)
        self._last_active_intake = current
        if resumed:
            self._resume_backfill_gids.update(resumed)
        return resumed

    def schedule_source_backfill(self, gids: list[str]) -> None:
        self._resume_backfill_gids.update(str(g) for g in gids if g)
        self.notify_intake()

    def _seed_one_page(self, cfg: dict, v2: dict, *, limit: int = 200) -> int:
        """Run at most one paginated seed batch (for non-blocking startup & source resume)."""
        total_seeded = 0
        # 1) Targeted backfill for any source(s) that resumed from paused!
        if self._resume_backfill_gids:
            gids = sorted(
                g for g in self._resume_backfill_gids
                if g in cfg["sources"]
                and cfg["sources"][g]["enabled"]
                and cfg["sources"][g]["models"]
                and effective_intake_model(v2, g) != "paused"
            )
            self._resume_backfill_gids.clear()
            if gids:
                after_at, after_id = 0.0, ""
                while True:
                    n, after_at, after_id, has_more = self.cache.seed_untracked_batch(
                        gids,
                        model=v2["intake_model"],
                        config_version=int(v2.get("intake_config_version", v2.get("config_version", 1))),
                        limit=limit,
                        after_at=after_at,
                        after_id=after_id,
                    )
                    total_seeded += n
                    if not has_more:
                        break
        # 2) One chunk of startup migration if still pending.
        if self._seed_pending:
            sources = self._active_intake_sources(cfg, v2)
            if not sources:
                return total_seeded
            after_at, after_id = self._seed_cursor
            n, last_at, last_id, has_more = self.cache.seed_untracked_batch(
                sources,
                model=v2["intake_model"],
                config_version=int(v2.get("intake_config_version", v2.get("config_version", 1))),
                limit=limit,
                after_at=after_at,
                after_id=after_id,
            )
            total_seeded += n
            self._seed_cursor = (last_at, last_id)
            self._seed_pending = has_more
            if not has_more:
                self._seed_cursor = (0.0, "")
        return total_seeded

    def startup_sync(self, cfg: dict | None = None, *, max_batches: int = 0) -> int:
        """Run on startup or V2 enable: clean redundant jobs and paginate ALL unscored items at P3.

        When `max_batches=0` (default synchronous call), drains all pages cleanly so
        450+ item backlogs are fully queued. When `max_batches=1` (from async worker),
        queues one page at a time so live P1 items run between migration chunks.
        """
        if cfg is None:
            with closing(self.rt.db.connect()) as c:
                cfg = config(c, self.rt.s)
        v2 = self._v2(cfg)
        if not v2.get("enabled"):
            return 0
        removed = self.cache.migrate_redundant_history_intake_jobs()
        archived_n = self.cache.archive_existing_reaction_stickers()
        sources = self._active_intake_sources(cfg, v2)
        seeded = 0
        if sources:
            if not self._seed_pending:
                self._seed_cursor = (0.0, "")
            self._seed_pending = True
            batches = 0
            while self._seed_pending:
                seeded += self._seed_one_page(cfg, v2, limit=200)
                batches += 1
                if max_batches > 0 and batches >= max_batches:
                    break
        else:
            self._seed_pending = False
            self._seed_cursor = (0.0, "")
        self._startup_synced = True
        self._last_enabled_state = True
        self._last_config_version = int(v2.get("config_version", 1))
        self._last_active_intake = {
            gid: (effective_intake_model(v2, gid) if (src["enabled"] and src["models"]) else "paused")
            for gid, src in cfg["sources"].items()
        }
        if seeded or removed or archived_n:
            logger.info(
                "Relay V2.1 startup sync: cleaned=%d redundant history jobs, archived=%d reaction stickers, seeded=%d unscored items",
                removed, archived_n, seeded,
            )
        if seeded:
            self.notify_intake()
        return seeded
