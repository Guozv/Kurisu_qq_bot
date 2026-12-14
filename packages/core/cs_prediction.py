"""Bound a casual CS prediction to one subjective pick and one verified series result."""
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from packages.core.competition import TEAM_ALIASES, dated_recent


@dataclass(frozen=True)
class SeriesFact:
    sentence: str
    source: str
    day: str
    winner: tuple = ()
    loser: tuple = ()
    score: tuple = ()


def series_fact(teams, score, day, source, pair, today):
    if (len(teams) != 2 or len(score) != 2 or not dated_recent(day, today)
            or not isinstance(source, str) or not source.startswith("https://")):
        return None
    parts = urlsplit(source)
    if (parts.netloc.lower() not in {"hltv.org", "www.hltv.org"}
            or not re.fullmatch(r"/matches/\d+(?:/[\w-]+)?/?", parts.path)):
        return None
    sides = []
    for team in teams:
        aliases = next((names for names in TEAM_ALIASES.values()
                        if isinstance(team, str) and team.casefold() in {a.casefold() for a in names}), ())
        if not aliases:
            return None
        sides.append(aliases)
    if sides[0] == sides[1] or not any(team in pair for team in sides):
        return None
    if not all(type(x) is int and 0 <= x <= 3 for x in score) or max(score) == 0 or score[0] == score[1]:
        return None
    winner = int(score[1] > score[0])
    return SeriesFact(f"{int(day[5:7])}月{int(day[8:10])}日，{sides[winner][-1]} "
                      f"{score[winner]} 比 {score[1-winner]} 赢了{sides[1-winner][-1]}。", source, day[:10],
                      sides[winner], sides[1-winner], (score[winner], score[1-winner]))


def web_fact(results, pair, today):
    # Accept only a dated final score on a match page, with the names and scores in one record.
    aliases = "|".join(re.escape(a) for team in TEAM_ALIASES.values() for a in team)
    pattern = re.compile(rf"(?<![a-z0-9])({aliases})\s+([0-3])\s*[-:–比]\s*([0-3])\s+({aliases})(?![a-z0-9])", re.I)
    for row in results:
        for clause in re.split(r"[\n。;；]", row.text):
            day = re.search(r"\b20\d\d-\d\d-\d\d\b", clause)
            match = pattern.search(clause)
            if not (day and match and re.search(r"\b(?:final|defeated|finished)\b|完赛|全场赛果", clause, re.I)):
                continue
            if re.search(r"预测|预计|赔率|odds|predict|map\s*\d|第.{1,2}[张图]", clause, re.I):
                continue
            fact = series_fact([match[1], match[4]], [int(match[2]), int(match[3])], day[0],
                               row.url, pair, today)
            if fact:
                return fact
    return None
