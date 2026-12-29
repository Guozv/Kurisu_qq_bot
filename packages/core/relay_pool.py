"""One read-only view of the blind candidates, shared by the worker and the owner console."""

import json

from .relay_delivery import active, available
from .relay_state import scope
from .relay_topics import eligible, text_candidate

RETRY_SECONDS = 600


def pool(c, s, cache, gid, now, *, history, vision):
    """Prioritize untried material, then rotate retries by last failure, even after long outages."""
    used, failures = set(), {}
    for (batch,) in c.execute("SELECT candidates FROM relay_trials WHERE scope=? AND gid=?", (scope(s), gid)):
        used.update(json.loads(batch))
    for batch, status, at in c.execute(
        "SELECT batch,status,at FROM relay_decisions WHERE scope=? AND gid=? AND rule='' AND at>?",
        (scope(s), gid, now - 86400),
    ):
        if status.endswith("_error"):
            for k in json.loads(batch):
                failures[k] = max(failures.get(k, 0), at)
        elif status == "skipped":
            used.update(json.loads(batch))

    rows = cache.list(int(gid), limit=500)[0]
    permitted = {uid for uid in {r["uid"] for r in rows} if available(c, s, gid, uid)}
    stats = dict(history=0, waiting=0, settling=0, available=0)
    next_try = 0
    seen = {r["fingerprint"] for r in rows if r["id"] in used}
    ready = []
    # Count an out-of-scope repost only if there is no live copy within scope.
    outside = set()
    for row in reversed(rows):
        fp = row["fingerprint"]
        if fp in seen or row["uid"] not in permitted or not eligible(row):
            continue
        if not vision and not text_candidate(row):
            continue
        if row["historical"] and not history:
            outside.add(fp)
            continue
        seen.add(fp)
        last = failures.get(row["id"])
        if last is not None and last + RETRY_SECONDS > now:
            stats["waiting"] += 1
            next_try = min(next_try or last + RETRY_SECONDS, last + RETRY_SECONDS)
        elif row["at"] > now - 30:
            stats["settling"] += 1
        else:
            ready.append(row)
    ready.sort(key=lambda r: (failures.get(r["id"], 0), r["at"]))
    stats.update(history=len(outside - seen), available=len(ready))
    return ready, stats, next_try


def totals(c, s, cache, cfg, now):
    counts = dict(history=0, waiting=0, settling=0, available=0)
    earliest = 0
    restrict = cfg["blind"].get("history_source")
    for gid, source in cfg["sources"].items():
        if (restrict and gid != restrict) or not source["models"] or not active(c, s, cfg, gid):
            continue
        vision = source["images"] and cfg["probe"].get("vision", True)
        _, stats, retry = pool(c, s, cache, gid, now, history=gid == restrict, vision=vision)
        for name, value in stats.items():
            counts[name] += value
        if retry:
            earliest = min(earliest or retry, retry)
    return counts, earliest
