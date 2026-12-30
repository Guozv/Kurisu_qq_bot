"""Read-only, content-free counters for a fixed Kurisu maintenance window."""
import argparse
import json
import math
import sqlite3
import time
from contextlib import closing
from pathlib import Path


def snapshot(path, start, hours):
    end = start + hours * 3600
    if end > time.time():
        raise ValueError("Observation window still open")
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=8)) as c:
        c.execute("PRAGMA query_only=ON")
        c.execute("BEGIN")
        window = start, end
        counts = {(kind, outcome): (attempts, messages) for kind, outcome, attempts, messages in c.execute(
            """SELECT kind,outcome,count(*),sum(n) FROM chat_events WHERE at>=? AND at<?
            AND kind IN ('compression','compression_retry','expiry','exhausted','group_summary')
            GROUP BY kind,outcome""", window)}
        runs = sum(v[0] for k, v in counts.items() if k[0] == "compression")
        invalid = counts.get(("compression", "contradictory_ignorable_payload"), (0, 0))[0]
        result = dict(start=start, end=end, compression_attempts=runs, contradictions=invalid,
                      contradiction_pct=round(100 * invalid / runs, 2) if runs else None,
                      expired_unprocessed=counts.get(("expiry", "unprocessed"), (0, 0))[1],
                      exhausted=counts.get(("exhausted", "unprocessed"), (0, 0))[1],
                      recovered=counts.get(("compression_retry", "recovered"), (0, 0))[0],
                      member_summaries=counts.get(("group_summary", "success"), (0, 0))[0])
        for stage in ("queue", "turn"):
            samples = [v for v, in c.execute(
                """SELECT ms FROM agent_samples WHERE source='direct' AND stage=? AND at>=? AND at<?
                AND ms IS NOT NULL ORDER BY ms""", (stage, *window))]
            result[stage] = {"samples": len(samples), "p95_ms": round(samples[math.ceil(len(samples)*.95)-1])
                             if samples else None}
        result["notifications"] = {status: count for status, count in c.execute(
            "SELECT status,count(*) FROM outbox WHERE created_at>=? AND created_at<? GROUP BY status", window)
            if status in {"sent", "failed", "uncertain", "pending", "sending", "expired"}}
        result["sqlite_details"] = c.execute(
            "SELECT count(*) FROM agent_samples WHERE stage IN ('sqlite_tx','sqlite_wait') AND at>=? AND at<?",
            window).fetchone()[0]
        bins, total = c.execute(
            "SELECT count(*),coalesce(sum(samples),0) FROM agent_timing_minutes WHERE minute>=? AND minute<?",
            window).fetchone()
        result.update(sqlite_rows=bins, sqlite_grouped=total)
        return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path")
    parser.add_argument("start", type=int)
    parser.add_argument("hours", type=int, choices=(24, 168))
    args = parser.parse_args()
    print(json.dumps(snapshot(args.path, args.start, args.hours), allow_nan=False))
