"""Host-side, opt-in guard for a single rootless NeroNet gateway. Standard library only."""

import argparse
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time

GATEWAY = "kurisu-neronet"
BOT = "myllm-qqbot-qqbot-1"
DAY = 86400
BJT = timezone(timedelta(hours=8))
MIB = 1024 * 1024
# Count retained resources, not the virtual address space reserved by Electron.
LIMITS = {"maps_fd": 16000, "stack_pairs": 32000, "qq_anon_kib": 1280 * 1024}
PAIR_PRESSURE_KIB = 256 * 1024
GROWTH = "maps_and_stacks"
METRICS = (
    "pid",
    "start_ticks",
    "qq_rss_kib",
    "qq_anon_kib",
    "pte_kib",
    "swap_kib",
    "threads",
    "fd",
    "maps_fd",
    "vmas",
    "stack_pairs",
    "node_rss_kib",
)
# Only aggregate numbers leave the container. PID is different after each boot.
PROBE = r"""
set -euo pipefail
export LC_ALL=C
main=()
nodes=()
for d in /proc/[0-9]*; do
    exe=$(readlink "$d/exe") || continue
    case "$exe" in
        /opt/neronet/NeroNet/node) nodes+=("$d/status");;
        /opt/QQ/qq)
            parent=$(awk '/^PPid:/ {print $2}' "$d/status") || continue
            if [[ "$(readlink "/proc/$parent/exe")" = /opt/neronet/NeroNet/node ]]; then
                main+=("$d")
            fi;;
    esac
done
[[ "${#main[@]}" = 1 && "${#nodes[@]}" -gt 0 ]]
p=${main[0]}
"""
COUNTERS = r"""
pid=${p##*/}
start=$(awk '{print $22}' "$p/stat")
echo "$pid $start"
awk '/^VmRSS:/ {r=$2} /^RssAnon:/ {a=$2} /^VmPTE:/ {p=$2} /^VmSwap:/ {s=$2}
     /^Threads:/ {t=$2} END {print r,a,p,s,t}' "$p/status"
find "$p/fd" -ignore_readdir_race -maxdepth 1 -type l -lname "/proc/$pid/maps" -printf 'm\n' -o -type l -printf 'o\n' |
    awk '$1=="m" {n++} END {print NR,n+0}'
# Numeric coercion of hex strings returns 0 with default GNU awk. Convert
# aligned addresses to 4 KiB units, so subtraction stays exact on 64-bit.
awk '
function page(addr,   i,v) {
    v=0
    for(i=1;i<=length(addr)-3;i++) v=v*16+index("0123456789abcdef",substr(addr,i,1))-1
    return v
}
{
    split($1,r,"-")
    if (NF==5 && $2=="rw-p" && guard==(":" r[1]) && page(r[2])-page(r[1])==2048) n++
    guard=(NF==5 && $2=="---p" && page(r[2])-page(r[1])==1) ? ":" r[2] : ""
} END {print NR,n+0}' "$p/maps"
[[ "$(awk '{print $22}' "$p/stat")" = "$start" ]]
"""
PROBE += (
    COUNTERS
    + r"""
awk '/^VmRSS:/ {n+=$2} END {print n}' "${nodes[@]}"
"""
)


# smaps is relatively expensive. Read it only around eligible recoveries.
# The address, names and path list stay in the container.
STACK_PROBE = r"""
set -euo pipefail
p=/proc/$1
[[ "$(awk '{print $22}' "$p/stat")" = "$2" ]]
awk '
/^[0-9a-f]+-[0-9a-f]+ / {
    split($1,r,"-"); perm=$2; anon=(NF==5); pair=0
}
/^Size:/ {
    pair=(prev==(":" r[1]) && anon && perm=="rw-p" && $2==8192)
    prev=(anon && perm=="---p" && $2==4) ? ":" r[2] : ""
    n+=pair
}
/^Rss:/ && pair {rss+=$2}
/^Swap:/ && pair {swap+=$2}
END {print n+0,rss+0,swap+0}
' "$p/smaps"
[[ "$(awk '{print $22}' "$p/stat")" = "$2" ]]
"""


def stack_usage(s):
    out = docker(
        "exec",
        s["cid"],
        "nice",
        "-n",
        "10",
        "bash",
        "-c",
        STACK_PROBE,
        "stack-probe",
        str(s["pid"]),
        str(s["start_ticks"]),
    )
    count, rss, swap = map(int, out.split())
    if min(count, rss, swap) < 0 or abs(count - s["stack_pairs"]) > 32 or rss + swap > count * 8192:
        raise ValueError("inconsistent mapping snapshot")
    return rss + swap


def docker(*args, timeout=10):
    return subprocess.run(
        ["/usr/bin/docker", *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
        text=True,
        timeout=timeout,
    ).stdout.strip()


def identity():
    fmt = "{{.Id}} {{.State.StartedAt}} {{.State.Pid}} {{.State.Health.Status}}"
    cid, started, pid, health = docker("inspect", "--format", fmt, GATEWAY).split()
    if not re.fullmatch("[a-f0-9]{64}", cid) or int(pid) < 2:
        raise ValueError("invalid container")
    return cid, started, pid, health


def sample():
    cid, started, pid, health = identity()
    cg = next(x[3:] for x in Path(f"/proc/{pid}/cgroup").read_text().splitlines() if x.startswith("0::/"))
    root = Path("/sys/fs/cgroup") / cg.lstrip("/")
    if root.name not in (cid, f"docker-{cid}.scope"):
        raise ValueError("unexpected cgroup")
    current = int((root / "memory.current").read_text())
    stats = dict(line.split() for line in (root / "memory.stat").read_text().splitlines())
    metrics = docker("exec", cid, "nice", "-n", "10", "bash", "-c", PROBE)
    values = dict(zip(METRICS, map(int, metrics.split()), strict=True))
    if (
        min(values.values()) < 0
        or values["maps_fd"] > values["fd"]
        or values["stack_pairs"] * 2 > values["vmas"]
    ):
        raise ValueError("invalid counters")
    if identity() != (cid, started, pid, health):
        raise ValueError("gateway changed")
    return dict(
        at=int(time.time()),
        cid=cid,
        started=started,
        health=health,
        working_bytes=current - int(stats["inactive_file"]),
        anon_bytes=int(stats["anon"]),
        **values,
    )


def open_db(path, *, readonly=False):
    mode = "ro" if readonly else "rwc"
    return sqlite3.connect(path.resolve().as_uri() + f"?mode={mode}", uri=True, timeout=2)


def init(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS samples(at INTEGER PRIMARY KEY, boot TEXT, metrics TEXT, decision TEXT);
        CREATE TABLE IF NOT EXISTS attempts(at INTEGER PRIMARY KEY, reason TEXT, result TEXT);
        CREATE TABLE IF NOT EXISTS checks(at INTEGER PRIMARY KEY, before_json TEXT, after_json TEXT);
        CREATE INDEX IF NOT EXISTS samples_boot_time ON samples(boot,at);
    """)


def boot(s):
    return f"{s['cid']}:{s['started']}:{s['pid']}:{s['start_ticks']}"


def record(db, s):
    with db:
        db.execute(
            "INSERT INTO samples VALUES(?,?,?,?)",
            (s["at"], boot(s), json.dumps(s, separators=(",", ":")), "sampled"),
        )
        db.execute("DELETE FROM samples WHERE at < ?", (s["at"] - 30 * DAY,))


def surplus(s):
    return max(0, s["stack_pairs"] - s["threads"])


def growing(db, s, min_fd, min_pairs, min_surplus):
    """Compare two disjoint windows on one QQ boot, ignoring short bursts."""
    if min_fd < 4096 or min_surplus < 8192:
        return False
    # Compare the lowest recent values to the highest in an older, stable
    # baseline. A large one-off observation cannot create a low baseline.
    rows = db.execute(
        """SELECT at,metrics FROM samples WHERE boot=? AND at BETWEEN ? AND ?
           ORDER BY at LIMIT 16""",
        (boot(s), s["at"] - DAY, s["at"] - 1800),
    ).fetchall()
    if len(rows) < 16 or rows[-1][0] - rows[0][0] < 840:
        return False
    if any(b[0] - a[0] > 90 for a, b in zip(rows[:-1], rows[1:], strict=True)):
        return False
    older = [json.loads(row[1]) for row in rows]
    if any(x["health"] != "healthy" for x in older):
        return False
    return (
        min_fd - max(x["maps_fd"] for x in older) >= 64
        and min_pairs - max(x["stack_pairs"] for x in older) >= 96
        and min_surplus - max(surplus(x) for x in older) >= 96
    )


def sustained(db, s):
    """Require 15 minutes without a large gap and the same signal every time."""
    high = {k for k, threshold in LIMITS.items() if s[k] >= threshold}
    min_fd, min_pairs, min_surplus = s["maps_fd"], s["stack_pairs"], surplus(s)
    if not high and min_fd < 4096:
        return ""
    previous = s["at"]
    for ts, epoch, raw in db.execute("SELECT at,boot,metrics FROM samples ORDER BY at DESC LIMIT 21"):
        row = json.loads(raw)
        if epoch != boot(s) or row["health"] != "healthy" or not 0 <= previous - ts <= 90:
            return ""
        high = {k for k in high if row[k] >= LIMITS[k]}
        min_fd = min(min_fd, row["maps_fd"])
        min_pairs = min(min_pairs, row["stack_pairs"])
        min_surplus = min(min_surplus, surplus(row))
        if s["at"] - ts >= 900:
            if high:
                return ",".join(sorted(high))
            return GROWTH if growing(db, s, min_fd, min_pairs, min_surplus) else ""
        previous = ts
    return ""


def policy(db, s, allowed_id):
    if not allowed_id:
        return "observe_only"
    if s["cid"] != allowed_id:
        return "container_changed"
    last = db.execute("SELECT at,result FROM attempts ORDER BY at DESC LIMIT 1").fetchone()
    if last and last[1] not in ("online", "verified_manually"):
        return "manual_check"
    if last and s["at"] - last[0] < 7 * DAY:
        return "cooldown"
    if s["health"] != "healthy":
        return "not_healthy"
    if not sustained(db, s):
        return "watching"
    if s["at"] - datetime.fromisoformat(s["started"]).timestamp() < DAY:
        return "young_gateway"
    if not 3 <= datetime.fromtimestamp(s["at"], BJT).hour < 6:
        return "wait_night"
    return "check_idle"


def state(db, namespace, key):
    row = db.execute("SELECT value FROM state WHERE namespace=? AND key=?", (namespace, key)).fetchone()
    if not row:
        raise ValueError("missing supervisor state")
    return json.loads(row[0])


def online(db, now, *, since=0):
    sup = state(db, "qq_supervisor", "status")
    bot = state(db, "health", "qqbot")
    transport = state(db, "diagnostics", "last_transport_event")
    return (
        sup["status"] == "online"
        and not sup.get("pending_action")
        and bot["status"] == "running"
        and all(r["at"] > since and 0 <= now - r["at"] <= 60 for r in (sup, bot, transport))
    )


def idle_reason(db, now):
    if state(db, "qq_supervisor", "maintenance")["until"] > now:
        return "maintenance"
    if not online(db, now):
        return "offline_or_stale"
    recent = list(db.execute("SELECT at,kind FROM qq_observations WHERE at>=? ORDER BY at", (now - 180,)))
    if len(recent) < 5 or any(k != "online" for _, k in recent):
        return "unstable"
    if now - state(db, "diagnostics", "last_message_event")["at"] < 180:
        return "chat_active"
    for reason, query, args in (
        (
            "chat_active",
            """SELECT 1 FROM chat_deliveries WHERE created_at>? AND
             (created_at>? OR state NOT IN ('sent','failed','uncertain'))""",
            (now - 600, now - 180),
        ),
        (
            "model_active",
            """SELECT 1 FROM agent_samples WHERE at>?
             AND source IN ('private','direct','auto')""",
            (now - 180,),
        ),
        (
            "outbox_active",
            """SELECT 1 FROM outbox WHERE status='sending' OR
             (status='pending' AND next_attempt<=?) OR created_at>?""",
            (now + 180, now - 180),
        ),
        ("relay_active", "SELECT 1 FROM relay_deliveries WHERE at>? OR attempted>?", (now - 180, now - 180)),
        ("sticker_active", "SELECT 1 FROM sticker_auto_leases WHERE until_at>?", (now,)),
        ("admin_active", "SELECT 1 FROM admin_jobs WHERE state IN ('queued','running')", ()),
        (
            "agent_active",
            """SELECT 1 FROM agent_jobs WHERE state='running' OR
             (state='queued' AND next_at<=?)""",
            (now + 180,),
        ),
        (
            "goal_active",
            """SELECT 1 FROM agent_goals WHERE state='running' OR
             (state='queued' AND next_at<=?)""",
            (now + 180,),
        ),
    ):
        if db.execute(query + " LIMIT 1", args).fetchone():
            return reason
    return ""


@contextmanager
def locked(path):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def bot_connection(root, *, write=False):
    path = (root / "data/bot.sqlite3").resolve()
    mode = "rw" if write else "ro"
    return sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, timeout=2)


@contextmanager
def maintenance(root, owner):
    """Reserve only a short restart window. A competing maintenance lease wins."""
    with closing(bot_connection(root, write=True)) as db:
        with db:
            db.execute("BEGIN IMMEDIATE")
            now = time.time()
            busy = idle_reason(db, now)
            if not busy:
                value = json.dumps({"owner": owner, "reason": "neronet_guard", "until": now + 165})
                db.execute(
                    "UPDATE state SET value=? WHERE namespace='qq_supervisor' AND key='maintenance'", (value,)
                )
        try:
            yield busy
        finally:
            if not busy:
                with db:
                    db.execute(
                        """UPDATE state SET value='{"until":0,"reason":"neronet_guard"}'
                     WHERE namespace='qq_supervisor' AND key='maintenance' AND value=?""",
                        (value,),
                    )


def current_backend():
    fmt = (
        '{{range .Config.Env}}{{if eq (index (split . "=") 0) "QQ_PROTOCOL_BACKEND"}}'
        "{{println .}}{{end}}{{end}}"
    )
    return docker("inspect", "--format", fmt, BOT) == "QQ_PROTOCOL_BACKEND=neronet"


def wait_healthy(cid, old_start, seconds=85):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            found, started, _, status = identity()
        except (OSError, ValueError, subprocess.SubprocessError):
            time.sleep(4)
            continue
        if found != cid:
            return False
        if started != old_start and status == "healthy":
            return True
        time.sleep(4)
    return False


def wait_online(root, started, seconds=100):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        with closing(bot_connection(root)) as db:
            if online(db, time.time(), since=started):
                return True
        time.sleep(5)
    return False


def snapshot(s, reason):
    metrics = {key: s[key] for key in LIMITS}
    if reason == GROWTH:
        metrics["stack_kib"] = stack_usage(s)
    return metrics


def released(reason, before, after):
    keys = ("maps_fd", "stack_pairs", "stack_kib") if reason == GROWTH else reason.split(",")
    return all(after[key] * 2 <= before[key] for key in keys) and all(
        after[key] < limit for key, limit in LIMITS.items()
    )


def restart_if_idle(db, s, root, allowed_id):
    with locked(root / "data/deploy.lock"):
        # Check the actual backend and the immutable ID after acquiring the deployment lock.
        if not current_backend():
            return "backend_changed"
        with closing(bot_connection(root)) as bot:
            busy = idle_reason(bot, time.time())
        if busy:
            return busy
        # Avoid a quiet gap inside an active conversation or a notification batch.
        time.sleep(10)
        fresh = sample()
        if boot(fresh) != boot(s) or policy(db, fresh, allowed_id) != "check_idle" or not current_backend():
            return "conditions_changed"
        at = fresh["at"]
        reason = sustained(db, fresh)
        before = snapshot(fresh, reason)
        if reason == GROWTH and before["stack_kib"] < PAIR_PRESSURE_KIB:
            return "low_stack_pressure"
        with maintenance(root, f"neronet-{at}") as busy:
            if busy:
                return busy
            with db:
                db.execute("INSERT INTO attempts VALUES(?,?,?)", (at, reason, "unconfirmed"))
                db.execute("INSERT INTO checks VALUES(?,?,NULL)", (at, json.dumps(before)))
            # Persist the attempt BEFORE the side effect. A crash or unknown result
            # never schedules another restart, even if systemd starts us again.
            try:
                docker("restart", "--time", "25", allowed_id, timeout=42)
            except (subprocess.SubprocessError, OSError):
                pass  # Docker may have accepted the request. Verify without retrying.
            ready = wait_healthy(allowed_id, s["started"])
        # Only accept fresh QQ traffic and supervisor observations after the maintenance window.
        result, after = "manual_check", None
        if ready and wait_online(root, time.time()):
            new = sample()
            if (
                new["cid"] == allowed_id
                and new["start_ticks"] != fresh["start_ticks"]
                and new["started"] != fresh["started"]
                and new["health"] == "healthy"
                and current_backend()
            ):
                after = snapshot(new, reason)
                result = "online" if released(reason, before, after) else "still_high"
        with db:
            if after is not None:
                db.execute("UPDATE checks SET after_json=? WHERE at=?", (json.dumps(after), at))
            db.execute("UPDATE attempts SET result=? WHERE at=?", (result, at))
        return result


def tick(db, root, allowed_id):
    s = sample()
    record(db, s)
    decision = policy(db, s, allowed_id)
    if decision == "check_idle":
        try:
            decision = restart_if_idle(db, s, root, allowed_id)
        except BlockingIOError:
            decision = "deployment_busy"
    with db:
        db.execute("UPDATE samples SET decision=? WHERE at=?", (decision, s["at"]))
    return decision


def summary(db):
    last = db.execute("SELECT at,boot,metrics,decision FROM samples ORDER BY at DESC LIMIT 1").fetchone()
    if not last:
        return {"state": "no_data"}
    at, epoch, raw, decision = last
    s = json.loads(raw)
    result = {
        "sample": datetime.fromtimestamp(at, BJT).isoformat(),
        "age_s": int(time.time() - at),
        "state": decision,
        "health": s["health"],
        "working_mib": round(s["working_bytes"] / MIB, 1),
        "qq_rss_mib": round(s["qq_rss_kib"] / 1024, 1),
        "qq_anon_mib": round(s["qq_anon_kib"] / 1024, 1),
        "node_rss_mib": round(s["node_rss_kib"] / 1024, 1),
        **{k: s[k] for k in ("fd", "maps_fd", "vmas", "stack_pairs", "threads")},
        "last_restart": db.execute(
            "SELECT at,reason,result FROM attempts ORDER BY at DESC LIMIT 1"
        ).fetchone(),
    }
    if (
        result["last_restart"]
        and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='checks'").fetchone()
    ):
        check = db.execute(
            "SELECT before_json,after_json FROM checks WHERE at=?", (result["last_restart"][0],)
        ).fetchone()
        if check:
            result["last_check"] = {
                "before": json.loads(check[0]),
                "after": json.loads(check[1]) if check[1] else None,
            }
    for hours in (1, 24, 168):
        first, count = db.execute(
            "SELECT min(at),count(*) FROM samples WHERE boot=? AND at>=?", (epoch, at - hours * 3600)
        ).fetchone()
        then = json.loads(db.execute("SELECT metrics FROM samples WHERE at=?", (first,)).fetchone()[0])
        result[f"change_{hours}h"] = {
            "observed_minutes": round((at - first) / 60),
            "samples": count,
            "qq_anon_mib": round((s["qq_anon_kib"] - then["qq_anon_kib"]) / 1024, 2),
            "maps_fd": s["maps_fd"] - then["maps_fd"],
            "stack_pairs": s["stack_pairs"] - then["stack_pairs"],
        }
    return result


def confirm_restored(db, root, at):
    """Acknowledge a specific failed attempt only after checking the real gateway."""
    with closing(bot_connection(root)) as bot:
        if not (identity()[3] == "healthy" and current_backend() and online(bot, time.time(), since=at)):
            raise ValueError("not online")
    with db:
        result = db.execute(
            """UPDATE attempts SET result='verified_manually'
            WHERE at=? AND at=(SELECT max(at) FROM attempts)
            AND result IN ('manual_check','unconfirmed','still_high')""",
            (at,),
        )
        if result.rowcount != 1:
            raise ValueError("unknown attempt")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.home() / "myllm")
    parser.add_argument("--data", type=Path, default=Path.home() / ".local/state/kurisu-neronet-guard")
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument("--report", action="store_true")
    actions.add_argument("--check", action="store_true", help="Live, read-only preflight")
    actions.add_argument("--tick", action="store_true")
    actions.add_argument("--confirm-restored", type=int, metavar="ATTEMPT_TIMESTAMP")
    args = parser.parse_args()
    path = args.data / "guard.sqlite3"
    if args.report:
        with closing(open_db(path, readonly=True)) as db:
            print(json.dumps(summary(db), indent=2))
        return
    if args.check:
        s = sample()
        s.pop("cid")
        with closing(bot_connection(args.root)) as bot:
            print(
                json.dumps(
                    dict(s, backend_matches=current_backend(), idle_block=idle_reason(bot, time.time()))
                )
            )
        return
    os.umask(0o077)
    args.data.mkdir(parents=True, exist_ok=True, mode=0o700)
    with locked(args.data / "timer.lock"), closing(open_db(path)) as db:
        init(db)
        if args.confirm_restored is not None:
            confirm_restored(db, args.root, args.confirm_restored)
            print("Recovery acknowledged. Cooldown preserved.")
            return
        decision = tick(db, args.root, os.environ.get("KURISU_NERONET_RECOVERY_ID", ""))
        if decision in ("online", "manual_check", "container_changed", "still_high"):
            print("NeroNet guard:", decision)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, subprocess.SubprocessError) as exc:
        print(f"NeroNet guard unavailable ({type(exc).__name__})", file=sys.stderr)
        sys.exit(1)
