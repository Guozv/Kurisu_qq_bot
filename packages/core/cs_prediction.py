"""Bound a casual CS prediction to one subjective pick and one verified series result."""
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from packages.core.competition import TEAM_ALIASES, dated_recent, mentions


@dataclass(frozen=True)
class SeriesFact:
    sentence: str
    source: str
    day: str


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
                      f"{score[winner]} 比 {score[1-winner]} 赢了{sides[1-winner][-1]}。", source, day[:10])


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


def pick_text(draft, pair):
    """Only subjective language can pass from the model to an unsupported prediction."""
    chosen = next((team for team in pair if any(re.search(
        r"(?:我(?:更)?看好|我押|我站|我选|押一手|我投)\s*" + re.escape(a), draft, re.I) for a in team)), None)
    if chosen is None:
        chosen = next((team for team in pair if any(mentions(draft, a) for a in team)), pair[0])
    alias = "|".join(re.escape(a) for a in chosen)
    pick = re.fullmatch(rf"(?:这场|这回|这次)?[，, ]*(?:我(?:个人)?(?:押|选|站|看好|更看好|投|猜)|押|选|站)"
                        rf"(?:一手|一票|一边|在)?\s*(?:{alias})(?:这边|一票|能赢|赢)?[。！!，, ]*"
                        r"(?:这票我先投了|就这么定了|算我一票|我先把话放这儿|这票算我的|猜错了算我的|纯属直觉)?[。！!]?",
                        draft.strip(), re.I)
    if pick and len(draft.strip()) >= 5:
        return draft.strip().rstrip("，, ") + ("" if draft.strip()[-1] in "。！!" else "。")
    return f"这场我押{chosen[-1]}，这票算我的。"
