"""Bound a casual CS prediction to one subjective pick and one verified series result."""
import re
from dataclasses import dataclass
from datetime import date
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


_SEP = r"[\s…·.：:]*"
_CLAIM = re.compile(
    r"\d|[一二两三四五六七八九十零]+(?:比|胜|负|场|局|连)|最近|近期|近况|战绩|排名|胜率|赔率|"
    r"刚(?:赢|输|打|拿)|赢过|输过|击败|打败|连[赢胜败跪输]|全[赢胜败输]|赢了|输了|拿下了|输给|"
    r"目前|本赛季|上一场|上轮|上场比赛|昨天|前天|上周|状态|手感|手(?:正|还|发)?[热凉冷]|火热|低迷|势头|疲软|发挥稳定|换(?:人|帅|了|狙击手)|伤病|伤停|阵容|教练|"
    r"残局|地图池|枪法|防守|进攻|打法|战术|指挥|个人能力|硬实力|冠军|世界第|队内|"
    r"\b(?:donk|rating|bo[1357]|rank(?:ed|ing)?|ancient|dust|mirage|nuke|inferno)\b", re.I)
_NOTE = re.compile(r"\s*[（(]\s*(?:注[：:]|仅供|声明|免责声明|个人观点|个人预测|纯属预测|纯属个人|不构成|别拿|没有资料)[^（）()\n]*[）)]\s*$")
_REASK = re.compile(r"还是[^。！？!?\n]{1,45}[？?]|你(?:想|要)(?:听|看)分析|仅供参考|免责声明|不构成.{0,6}建议")


def _aliases(teams):
    values = {a for names in teams for a in names}
    return "|".join((r"(?<![a-z0-9])" + re.escape(a) + r"(?![a-z0-9])"
                     if a.isascii() else re.escape(a)) for a in sorted(values, key=len, reverse=True))


def selected_pick(draft, pair):
    """Read affirmative commitments in clause order; team mentions alone are not votes."""
    aliases = _aliases(pair)
    names = {a.casefold(): team for team in pair for a in team}
    verb = re.compile(rf"(?:押注?|看好|选择?|站|投|猜|偏向|倾向于?|赌|支持|更信|票给)"
                      rf"(?:一手|一票|在|给)?{_SEP}(?P<team>{aliases})(?:这边|能赢|会赢|赢|吧)?", re.I)
    head = re.match(rf"^\s*(?P<pick>(?P<name>{aliases})\s*(?:吧|啊|这边|能赢|会赢|赢)?)(?=[，,。！!；;\s]|$)", draft, re.I)
    if head and not re.match(r"\s*(?:还是|或者|和|对阵|vs\b)", draft[head.end():], re.I):
        initial = (names[head["name"].casefold()], head["pick"].strip())
        if head["pick"].strip().endswith(("吧","能赢","会赢")) and not re.search(r"我(?:改|最终改)(?:押|选|投)", draft[head.end():]):
            return initial
    else:
        initial = None
    picks = []
    for clause in re.findall(r"[^，,。；;！!？?\n]+", draft):
        for m in verb.finditer(clause):
            pre, post = clause[:m.start()].strip(), clause[m.end():].strip()
            if re.search(r"不|没|假如|要是|如果|以为|谁说|别人|你说|他说|有人说|[「“\"『]", pre):
                continue
            if post.startswith(("还是","或","和","与","对阵")):
                continue
            # A first-person subject may have adverbs such as “直觉上” between it and the verb.
            own = pre.rfind("我")
            lead = pre[own:] if own >= 0 else pre
            if own < 0 and not re.fullmatch(r"(?:那|就|但|不过|还是|个人|直觉上?|这场|这回|偏要|先|更|真要说|这票)*", lead):
                continue
            picks.append((names[m["team"].casefold()], lead + m[0], pre))
    if picks:
        if all(team == picks[-1][0] for team, _, _ in picks) or picks[-1][2].startswith(("但","不过","最终")):
            return picks[-1][:2]
        return None, ""
    return initial or (None, "")


def _attested(draft, selected, fact, today):
    """Mask only claims actually entailed by this dated series, before checking the rest."""
    if not fact:
        return draft, False
    rest = draft.replace(fact.sentence, "")
    if fact.winner and fact.loser:
        win, lost = _aliases((fact.winner,)), _aliases((fact.loser,))
        actor = rf"(?:(?:{win}|他们)\s*)?" if selected == fact.winner else rf"(?:{win})\s*"
        day = r"(?P<day>昨天|前天|\d{1,2}月\d{1,2}[日号])?"
        clause = re.compile(rf"(?P<start>^|[，,。；;！!\n])\s*{actor}{day}\s*(?P<rhetoric>不是)?"
                            rf"(?:刚刚?|近期)?\s*(?:(?P<w>[0-3])\s*[-–:：比]\s*(?P<l>[0-3])\s*)?"
                            rf"(?:赢过|赢了|击败过|击败了)(?:一次)?\s*(?:{lost})(?P<ending>吗|嘛)?"
                            rf"(?=[，,。；;！!？?\s]|$)", re.I)
        played = date.fromisoformat(fact.day)
        def verified(match):
            if match["rhetoric"] and match["ending"] not in {"吗", "嘛"}:
                return match[0]
            if match["w"] and (int(match["w"]), int(match["l"])) != fact.score:
                return match[0]
            when = match["day"]
            if when in {"昨天", "前天"}:
                if today is None or (today - played).days != (1 if when == "昨天" else 2):
                    return match[0]
            elif when and tuple(map(int, re.findall(r"\d+", when))) != (played.month, played.day):
                return match[0]
            return match["start"]
        rest = clause.sub(verified, rest)
    used = rest != draft
    if used:
        rest = re.sub(r"我(?:就)?(?:先)?押(?:个)?状态延续", "", rest)
    return rest, used


def _unsourced_team_description(text, pair):
    # A team's name is public input. Its experience and style of play are not implied by that name.
    aliases = _aliases(pair)
    for clause in re.split(r"[，,。；;！!？?\n]", text):
        if not re.search(rf"{aliases}|他们|这(?:支|种)队|对手|对面", clause, re.I):
            continue
        if re.search(r"押|我.{0,5}(?:站|看好|选|投|猜|信|喜欢|爱看|乐意看|偏向)|"
                     r"直觉|队名|名字|叫法|虽然|虽说|就算|要是|如果|哪怕", clause):
            continue
        if re.fullmatch(rf"\s*(?:{aliases})\s*(?:吧|啊|这边|能赢|会赢|赢)?\s*", clause, re.I):
            continue
        return True
    return False


def pick_text(draft, pair, fact=None, today=None):
    """Keep a clear personal call in its own voice, with at most one verified result."""
    # Remove the model's trailing editorial note without losing the actual prediction.
    body = _NOTE.sub("", draft.strip())
    selected, pick = selected_pick(body, pair)
    if selected is None:
        return ""  # The caller can request a bounded clarification; never substitute another team.
    rest, grounded = _attested(body, selected, fact, today)
    # Numbers that belong to a team's own name (e.g. G2) carry no score information.
    residual = re.sub(_aliases(pair), "", rest, flags=re.I)
    residual = re.sub(r"(?<![刚又已])输了(?:我(?:也|就)?|也|就)?(?:认(?:账|了)?|算我的)(?=[，,。！!\s]|$)", "", residual)
    if (_CLAIM.search(residual) or _unsourced_team_description(rest, pair) or _REASK.search(body) or len(body) > 150
            or "\n" in body or re.search(r"\[\[|https?://|[（(]\s*注[：:]", residual)):
        body = ("我押" + pick if pick.casefold() in {a.casefold() for a in selected} else pick) + "。"
        grounded = False
    if fact and not grounded:
        if body[-1] not in "。！？!?.":
            body += "。"
        body += fact.sentence
    return body
