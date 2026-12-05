"""Bounded, read-only HLTV queries over records the current CS2 group may use."""

import json
import re
import sqlite3
from contextlib import closing
from itertools import islice
from zoneinfo import ZoneInfo

from packages.core.cs_hltv import _source_link
from packages.core.cs_memory import (
    LIVE_TTL, MAP_QUERY, MATCH_QUERY, REPORT_WINDOW, _clean, _instances, _integer, _known_names,
    _match_rank, _matches, _mentions, _snapshot, _stamp, _team_names, _when,
)

MAX_TEXT = 2800
RECORDS_PAGE = 6
OFFICIAL = "https://www.hltv.org"
LANDING = {"赛程": "/matches", "赛果": "/results", "数据": "/stats", "BP": "/matches",
           "战队": "/stats/teams", "选手": "/stats/players", "赛事": "/events"}


def _daytime(stamp):
    return stamp[5:16].replace("T", " ") if stamp else "时间待定"


def _identifier(text):
    first, sep, rest = text.partition(" ")
    if re.fullmatch(r"[1-9]\d{0,9}", first):
        return f"matches/{first}{sep}{rest}"
    if first.startswith(("http://", "https://")):
        link = _source_link(first, "match", relative=False)
        # Preserve only verified numeric ID, never use the supplied URL for I/O.
        if not link:
            raise ValueError("Unsupported link")
        return f"matches/{link[0]}{sep}{rest}"
    return text


def _bounded(header, blocks, footer=""):
    lines = [header]
    length = len(header) + len(footer) + 45
    for block in blocks:
        if length + len(block) + 2 > MAX_TEXT:
            lines.append("其余记录未展开，可按比赛或选手缩小范围。")
            break
        lines.append(block)
        length += len(block) + 2
    if footer:
        lines.append(footer)
    return "\n\n".join(lines)


def _no_results(mode, target):
    reason = "本群当前订阅的已保存记录里，没找到匹配的比赛。" if target else "本群当前订阅暂没有可用的这类记录。"
    return f"{reason}\nHLTV 入口：{OFFICIAL}{LANDING[mode]}"


def _pair(names):
    return " vs ".join(names) if len(names) == 2 else "对阵待定"


def _score(value):
    return "–".join(map(str, value)) if value else "-"


def _fixture_lines(observed, fixtures, played, query, now, zone):
    for item in sorted(fixtures, key=lambda row: _stamp(row.get("start_at")) or float("inf")):
        midd = item["match_id"]
        if played.get(midd, {}).get("series") or query and not _match_rank(item, _known_names(item), query):
            continue
        start = _stamp(item.get("start_at"))
        if start and start < now - LIVE_TTL and item["state"] != "live":
            continue
        if item["state"] == "live":
            phase = "采集时进行中" if now - observed <= LIVE_TTL else "进行状态待核实"
        else:
            phase = "开赛状态待核实" if start and start < now else "计划开赛"
        line = f"{_daytime(_when(start, zone))}  {_pair(_team_names(item.get('teams')))} · {phase}"
        event = _clean(item.get("event_name"), 84)
        yield "\n".join(filter(None, (line, event, f"比赛 ID {midd}")))


def _metric(player, key, fmt, suffix=""):
    return f"{player[key]:{fmt}}{suffix}" if key in player else "-"


def _stats_lines(stats, query):
    requested = [p for p in stats if _mentions(query, p["player"])] if query else []
    for p in requested or stats[:12]:
        kda = "/".join(str(p.get(k, "-")) for k in ("K", "D", "A"))
        yield (f"{p['player']}  {kda} · {_metric(p, 'HS_pct', '.1f', '%')} · {_metric(p, 'Swing_pct', '+.2f', '%')}"
               f" · {_metric(p, 'Rating_3', '.2f')} · {_metric(p, 'ADR', '.1f')} · {_metric(p, 'KAST_pct', '.1f', '%')}")


def _report_lines(played, query, detail, zone):
    subject = MAP_QUERY.sub("", query).strip()
    for match, _ in _instances(played, query, zone, include_stats=detail, detail_limit=4, targeted=bool(subject)):
        lines = [f"{_pair(match['teams'])}  {_score(match['score'])} · {match['scope']}",
                 " · ".join(filter(None, (_daytime(match["start_at"]), match["event"], f"比赛 ID {match['match_id']}")))]
        if maps := match["maps"]:
            lines.append(" / ".join(f"图{m['no']} {m['map']} {_score(m['score'])}" for m in maps))
        if detail:
            blocks = [("全场", match.get("whole_series_stats", [])),
                      *((f"图{m['no']} {m['map']}", m.get("map_stats", [])) for m in maps)]
            present = [(label, rows) for label, rows in blocks if rows]
            if present:
                lines.append("K/D/A · 爆头率 · Swing · Rating 3.0 · ADR · KAST")
                for label, rows in present:
                    lines.append(label)
                    lines.extend(_stats_lines(rows, query))
            else:
                lines.append("这部分没有可确认的选手数据。")
        if match["source"]:
            lines.append(match["source"])
        yield "\n".join(lines)


def _veto(service, scope, query, names, now):
    with closing(service.db.connect()) as conn:
        conn.execute("PRAGMA busy_timeout=300")
        conn.execute("BEGIN")
        if scope.target_id not in service._allowed_groups(conn) or not service._enabled(conn):
            return []
        rules = list(conn.execute("SELECT kind,source_id,created_at FROM cs_subscriptions WHERE group_id=?", (scope.target_id,)))
        rows = conn.execute("SELECT match_id,event_id,team_ids,text,created_at FROM cs_veto WHERE group_id=? AND created_at>=? "
                            "ORDER BY created_at DESC LIMIT 30", (scope.target_id, now - REPORT_WINDOW))
        found = []
        for row in rows:
            if not any(r["created_at"] <= row["created_at"] and
                       _matches(r, row["event_id"], json.loads(row["team_ids"])) for r in rules):
                continue
            text = "\n".join(_clean(line, 120) for line in row["text"][:2000].splitlines()[:15])
            if query and not ((not MATCH_QUERY.search(query) and _mentions(text, query)) or
                              _match_rank({"match_id": row["match_id"]}, names.get(row["match_id"], ()), query)):
                continue
            found.append(text)
            if len(found) == 3:
                break
    return found


def query_hltv(service, scope, mode, target=""):
    """Render a scoped result without invoking a crawler, external API, or LLM."""
    if mode not in LANDING:
        raise ValueError("Unsupported query")
    if scope.kind != "group" or scope.bot_id != service.settings.bot_qq or not _integer(scope.target_id):
        return "请在允许的群聊中使用，或由主人在私聊中指定允许的群号。"
    if not isinstance(target, str) or len(target) > 360:
        return "查询太长，请使用战队、选手名或 HLTV 比赛链接。"
    try:
        query = _identifier(_clean(target, 360))
        now = service.clock()
        zone = ZoneInfo(service.settings.timezone)
        snapshot = _snapshot(service, scope.target_id, now)
        if snapshot is None:
            return _no_results(mode, target)
        observed, fixtures, played = snapshot
        if mode == "赛程":
            if observed is None:
                return "本群的赛程快照还未更新，暂时不能确认开赛时间。\n" + OFFICIAL + LANDING[mode]
            blocks = list(islice(_fixture_lines(observed, fixtures, played, query, now, zone), RECORDS_PAGE))
            footer = f"HLTV 赛程快照 · {_daytime(_when(observed, zone))}（{zone.key}）"
        elif mode == "BP":
            names = {x["match_id"]: _known_names(x) for x in fixtures}
            for match_id, entry in played.items():
                names[match_id] = _known_names(entry["series"] or entry["map"][0])
            blocks = _veto(service, scope, query, names, now)
            footer = "HLTV · 本群已记录的地图禁选"
        else:
            detail = mode in {"数据", "选手"} or bool(MAP_QUERY.search(query))
            blocks = list(islice(_report_lines(played, query, detail, zone), 1 if detail and not query else 3))
            if not blocks and mode in {"战队", "赛事"} and observed:
                blocks = list(islice(_fixture_lines(observed, fixtures, played, query, now, zone), RECORDS_PAGE))
                footer = f"HLTV 赛程快照 · {_daytime(_when(observed, zone))}（{zone.key}）"
            else:
                footer = "HLTV · 本群订阅的最近 30 天战报（- 表示未确认/未收录）"
    except (sqlite3.Error, ValueError, TypeError, KeyError, IndexError, OverflowError):
        return "暂时无法读取本群的这类 HLTV 资料。请稍后再试，或打开官网查看。\n" + OFFICIAL + LANDING[mode]
    if not blocks:
        return _no_results(mode, target)
    return _bounded(f"HLTV · {mode}", blocks, footer)
