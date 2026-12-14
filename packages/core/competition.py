"""Shared public team aliases and evidence checks for time-scoped competition questions."""

import re
from datetime import date, timedelta

TEAM_ALIASES = {
    "falcons": ("Falcons", "Team Falcons", "猎鹰"),
    "furia": ("FURIA", "FURIA Esports", "黑豹"),
    "navi": ("NAVI", "Natus Vincere", "纳威"),
    "g2": ("G2", "G2 Esports", "G2"),
    "spirit": ("Spirit", "Team Spirit", "绿龙"),
    "vitality": ("Vitality", "Team Vitality", "小蜜蜂"),
    "mouz": ("MOUZ", "mousesports", "老鼠队"),
}
CS_DOMAIN = re.compile(r"(?<![a-z0-9])(?:cs2?|hltv|counter[- ]strike)(?![a-z0-9])|反恐精英|瑞士轮", re.I)
# A numbered 图 can also be a photo. Keep the ordinal separate from the
# surrounding match vocabulary, and never parse “八图合计” as “图八”.
MAP_QUERY = re.compile(
    r"图\s*([一二三四五六七八九1-9])(?![0-9])|第\s*([一二三四五六七八九1-9])\s*张?图"
    r"|(?<![第\d])([一二三四五1-5])图(?!汇总|合计|总计|平均|均值|数据|统计)"
    r"|(?<![a-z])map\s*#?([1-9])(?!\d)", re.I,
)
DECIDING_MAP = re.compile(r"末图|最后(?:一|1)?张?图|决胜图|决胜局|回家局|生死局|淘汰局")
MATCH_LANGUAGE = re.compile(
    r"rating|ADR|KAST|K[ /-]D|BO[135]|比赛|赛事|战队|选手|比分|赛点|首杀|淘汰赛|"
    r"全场|系列赛|单图|地图池|加时赛|八强|(?:多|[二三四五六七八九十\d]+)张?(?:地图|图).{0,6}(?:汇总|均值|平均)", re.I,
)
PHOTO_LANGUAGE = re.compile(r"照片|截图|图片|相片|原图|图[里中上]|颜色|色块|构图|画面|像素|本轮附有")
MAP_POLICY = (
    "这里的图指比赛地图。按当前补充的图号理解追问，区分单图、系列赛全场和整项赛事的多图汇总。"
    "只用同一选手、同场、同图、同指标的资料核对。不能拿其他图或赛事均值反驳对方的单图数据。"
    "追问补了图号，引用里的汇总数字仍然只属于汇总。缺少同图证据时，不肯定也不否定该图的具体数值。"
    "旧回答混淆范围就简短认错。缺单图证据时，评价可按对方给的数值作假设，别说已核实，别编比赛细节。"
)


def map_number(text):
    match = MAP_QUERY.search(text)
    if match:
        digit = next(v for v in match.groups() if v)
        return int(digit) if digit.isdecimal() else "一二三四五六七八九".index(digit) + 1
    english = re.search(r"\b(first|second|third|fourth|fifth) map\b", text, re.I)
    if english:
        return ("first", "second", "third", "fourth", "fifth").index(english[1].lower()) + 1


def match_map_question(text, context=()):
    """Resolve short map references even when there is no local CS subscription."""
    if PHOTO_LANGUAGE.search(text):
        return False
    if DECIDING_MAP.search(text):
        return True
    if not ("单图" in text or map_number(text)):
        return False
    for s in (text, *context[:2]):
        if PHOTO_LANGUAGE.search(s):
            return False
        if CS_DOMAIN.search(s) or MATCH_LANGUAGE.search(s) or DECIDING_MAP.search(s) or teams_in(s):
            return True
    return False


_AGGREGATE = re.compile(
    r"汇总|合计|总计|平均|均值|整届|整体|整场|全场|系列赛|赛事(?:总|数据|统计)|"
    r"(?<!第)(?:[二三四五六七八九十]+|\d+)\s*张?(?:地图|图)|"
    r"\b(?:overall|average|across|combined|series|tournament|event|all maps|\d+\s+maps)\b", re.I,
)
_RATING = re.compile(r"rating\s*(?:[23]\.0\s*)?(?:[:：为是达]|of|was|is)?\s*(?![23]\.0\b)\d\.\d+|"
                     r"\d\.\d+\s*(?:的\s*)?rating", re.I)


def map_stat_excerpts(question, topic, row):
    """Do not join a map mentioned in one sentence to an unrelated aggregate."""
    number = map_number(question)
    rating = re.search("rating", question, re.I)
    title_map = map_number(row.title) if not _AGGREGATE.search(row.title) else None
    excerpts = []
    for part in (row.title, row.summary, row.text):
        for clause in re.split(r"[。！？!?；;\n]|\.\s+", part):
            if not mentions(clause, topic) or _AGGREGATE.search(clause):
                continue
            identified = map_number(clause) or title_map
            if number:
                if identified != number:
                    continue
            elif not (DECIDING_MAP.search(clause) or re.search(r"deciding map|decider", clause, re.I)
                      or ("单图" in question and not DECIDING_MAP.search(question) and identified)):
                continue
            if rating and not any(mentions(piece, topic) and _RATING.search(piece)
                                  for piece in re.split(r"[，,]", clause)):
                continue
            excerpts.append(clause.strip())
    return tuple(dict.fromkeys(excerpts))


def repeats_aggregate_rating(text, context):
    """Check the original scope even if the reply drops all aggregate wording."""
    def figures(value):
        return {n.rstrip("0") for n in re.findall(r"(?<!\d)\d+\.\d+(?!\d)", value)}

    claimed = figures(text)
    return bool(claimed) and any(
        _AGGREGATE.search(anchor) and re.search(r"rating|评分", anchor, re.I) and claimed & figures(anchor)
        for anchor in context[:2]
    )


def aggregate_refutation(text, question):
    """A different aggregate is not a substitute, even without an explicit denial."""
    if not _AGGREGATE.search(text) or re.search(
        r"不能|没法|无法|不该|不代表|不矛盾|不冲突|混淆|混了|搞混|两码事|不同|两个口径", text
    ):
        return False
    figures = r"(?<!\d)\d+\.\d+(?!\d)"
    return bool(set(re.findall(figures, text)) - set(re.findall(figures, question)))


OTHER_GAME = re.compile(
    r"dota\s*2?|英雄联盟|王者荣耀|\bLOL\b|valorant|无畏契约|足球|篮球|美式橄榄球|\bNFL\b|\bNBA\b", re.I
)
MAJOR = re.compile(r"major|特锦赛", re.I)
CURRENT = re.compile(
    r"这次|这届|本届|本赛季|这赛季|最近|近期|目前|现在|今年|本月|这回|当前|latest|current", re.I
)
OUTLOOK = re.compile(
    r"夺冠|卫冕|出局|晋级|淘汰|几强|八强|四强|季后赛|还有.{0,4}(?:希望|机会)|有戏|还能打|(?:最近|近期).{0,5}(?:状态|表现|战绩|发挥)|状态怎么样|战绩如何|title chances|eliminated|qualif",
    re.I,
)
RECEPTION = re.compile(r"风评|口碑|评价如何|评价怎么样|reviews?|reception", re.I)
CHEER = re.compile(r"^.{1,32}(?:加油|冲鸭|冲啊|必胜)[！!。~～\s]*$")
LOCAL_RECORD = re.compile(
    r"(?:本群|群里|群内|我们群).{0,16}(?:赛程|赛果|记录|订阅|关注|战报|比分|BP)|"
    r"(?:订阅|关注)的.{0,10}(?:赛程|赛果|比赛|战队)",
    re.I,
)
CITIES = (
    ("新加坡", "Singapore"),
    ("科隆", "Cologne", "Köln"),
    ("布达佩斯", "Budapest"),
    ("奥斯汀", "Austin"),
    ("上海", "Shanghai"),
    ("哥本哈根", "Copenhagen"),
    ("布宜诺斯艾利斯", "Buenos Aires"),
    ("里约", "Rio"),
    ("巴黎", "Paris"),
)
_RECENT_DAYS = 21


def mentions(value, alias):
    if alias.isascii():
        return bool(re.search(r"(?<![a-z0-9])" + re.escape(alias) + r"(?![a-z0-9])", value, re.I))
    return alias in value


def teams_in(value):
    return tuple(names for names in TEAM_ALIASES.values() if any(mentions(value, a) for a in names))


def team_aliases(value):
    hits = teams_in(value)
    return hits[0] if len(hits) == 1 else ()


def duel_intent(text):
    if re.search(r"翻译|改写|润色|复述|照抄|只回|只发|原样|逐字|代码块|\bJSON\b", text, re.I):
        return "", ()
    pair = teams_in(text)
    if len(pair) != 2 or OTHER_GAME.search(text):
        return "", ()
    if re.search(r"谁赢了|谁输了|最终比分|实际赛果|最后几比几", text):
        return "result", pair
    if re.search(r"近期战绩|最近.{0,3}战绩|最新排名|现在.{0,3}排名", text) and not re.search(r"谁能赢|看好谁|押谁|几几开", text):
        return "form", pair
    if re.search(r"谁能赢|谁会赢|看好谁|押谁|几几开|更看好哪|哪(?:边|队)能赢", text):
        return "prediction", pair
    return "", ()


def sports_question(text):
    if re.search(r"上届|上次|去年|历史上|当年", text):
        return False
    years = re.findall(r"(?<!\d)20\d\d(?!\d)", text)
    if years and str(date.today().year) not in years:
        return False
    return bool(
        (CURRENT.search(text) or re.search(r"还能|还有.{0,4}希望|已经|了吗|应该|状态怎么样", text))
        and OUTLOOK.search(text)
        and (
            MAJOR.search(text)
            or CS_DOMAIN.search(text)
            or OTHER_GAME.search(text)
            or team_aliases(text)
            or re.search(r"赛季|联赛|球队|战队|选手|季后赛|锦标赛", text)
        )
    )


def sentiment_question(text):
    return bool(CURRENT.search(text) and RECEPTION.search(text))


def cs_question(text):
    return bool(not OTHER_GAME.search(text) and (CS_DOMAIN.search(text) or MAJOR.search(text)))


def edition_cities(value):
    return {names[0] for names in CITIES if any(mentions(value, a) for a in names)}


def edition_qualifier(question):
    """Keep unfamiliar explicit hosts as constraints instead of choosing another edition."""
    m = re.search(
        r"(?:这次|本届|这届|这回)\s*([\u3400-\u9fff]{2,12}|[A-Za-z][A-Za-z -]{1,24})\s*major", question, re.I
    )
    if m and m[1].strip().casefold() not in {"cs", "cs2", "csgo", "反恐精英"}:
        return m[1].strip()
    return ""


def edition_matches(question, event):
    if MAJOR.search(question) and not MAJOR.search(event):
        return False
    asked = edition_cities(question)
    years = set(re.findall(r"(?<!\d)20\d\d(?!\d)", question))
    qualifier = edition_qualifier(question)
    if qualifier and not asked and qualifier.casefold() not in event.casefold():
        return False
    return (not asked or bool(asked & edition_cities(event))) and (
        not years or any(y in event for y in years)
    )


def dated_recent(value, today, days=_RECENT_DAYS):
    try:
        day = date.fromisoformat(value[:10])
    except (TypeError, ValueError):
        return False
    return today - timedelta(days=days) <= day <= today


def game_matches(question, material):
    other = OTHER_GAME.search(question)
    if other:
        # Keep the title in the query and disallow another division of the same club.
        games = (
            ("dota", "刀塔"),
            ("英雄联盟", "league of legends", "lol"),
            ("valorant", "无畏契约"),
            ("王者荣耀", "honor of kings"),
            ("足球", "football", "soccer"),
            ("篮球", "nba"),
            ("nfl", "橄榄球"),
        )
        q, m = question.casefold(), material.casefold()
        return any(any(n in q for n in group) and any(n in m for n in group) for group in games)
    return not OTHER_GAME.search(material) if cs_question(question) else True


def team_status(span, aliases):
    subject = "(?:" + "|".join(re.escape(a) for a in aliases) + ")"
    if not any(aliases):
        return ""
    if re.search(
        r"若|如果|可能|有望|能否|能不能|是否|会不会|万一|\bcould\b|\bwould\b|\bmight\b|if they|if .* lose",
        span,
        re.I,
    ):
        return ""
    eliminated = (
        subject + r".{0,28}?(?:出局|遭(?:到)?淘汰|被.{0,12}淘汰|告别本届|止步|无缘|were eliminated|"
        r"was eliminated|are eliminated|bow(?:ed)? out|knocked out of|crash(?:ed)? out|were knocked out)"
        + r"|(?:eliminat(?:ed|e)|knock(?:ed)? out|淘汰了?)\s*(?:Team\s+)?"
        + subject
        + r"|sen[dt]\s+"
        + subject
        + r"\s+packing"
    )
    # Do not join a target from a page heading to a different team’s outcome.
    segments = re.split(r"[。.!?！？;；\n]|\s[|·]\s", span)
    if any(re.search(eliminated, segment, re.I) for segment in segments):
        return "eliminated"
    if re.search(
        subject + r".{0,35}?(?:晋级|闯入|锁定.{0,6}(?:强|名额)|reach(?:ed)? (?:the )?playoffs|"
        r"qualif(?:y|ied)|still in contention|仍在赛)",
        span,
        re.I,
    ):
        return "advanced"
    return ""


def confirmed_advancement(question, topic, results, support, *, event, today):
    """A qualified stage establishes a bounded result, not a season-wide prediction."""
    if not sports_question(question):
        return "", ()
    sides = team_aliases(question) or team_aliases(topic) or (topic,)
    side = "(?:" + "|".join(re.escape(name) for name in sides) + ")"
    for index in support:
        row = results[index - 1]
        if not competition_supports(question, topic, row, event, today, require_status="advanced"):
            continue
        for clause in re.split(r"[。！？!?;\n]+", row.summary + "。" + row.text):
            m = re.search(
                side + r"[^。！？!?;；]{0,42}?(?:晋级|闯入)\s*([四八]|十六|三十二|4|8|16|32)强", clause, re.I
            )
            if m and not re.search(r"上届|去年|将|可能|能否|如果|有望", clause):
                return f"这批资料能确认的是，{sides[0]} 在这站晋级了{m[1]}强。单场还说明不了整个赛季。", (
                    index,
                )
    return "", ()


def confirmed_elimination(question, topic, results, support, *, event, today):
    """Render eligibility from a dated source; keep series score and Swiss record distinct."""
    if not sports_question(question) or not re.search(r"夺冠|卫冕|晋级|出局|还有.{0,4}希望", question):
        return "", ()
    aliases = team_aliases(question) or team_aliases(topic) or (topic,)
    team = "(?:" + "|".join(re.escape(a) for a in aliases) + ")"
    for index in support:
        row = results[index - 1]
        material = row.title + "。" + row.summary + "。" + row.text
        clauses = re.split(r"[。！？!?;\n]+", material)
        if not competition_supports(question, topic, row, event, today, require_status="eliminated"):
            continue
        if not any(team_status(c, aliases) == "eliminated" for c in clauses):
            continue
        answer = "这届已经出局了。"
        for c in clauses:
            if team_status(c, aliases) != "eliminated" or re.search(
                r"上届|去年|曾在|回顾|last year|previous major", c, re.I
            ):
                continue
            m = re.search(
                team
                + r"(?:战队)?\s*(?:以)?\s*([01])\s*[-–:比]\s*2\s*(?:不敌|负于|输给)\s*([A-Za-z][\w.-]{1,22})",
                c,
                re.I,
            )
            if m:
                answer += f"{aliases[0]} {m[1]}–2 输给了 {m[2].rstrip('.')}。"
                break
            m = re.search(
                r"\b([A-Z][A-Za-z0-9.-]{1,22})\s+(?:beat|defeated)\s+" + team + r"\s+2[-–:]([01])\b", c, re.I
            )
            if m:
                answer += f"{aliases[0]} {m[2]}–2 输给了 {m[1]}。"
                break
        return answer, (index,)
    return "", ()


def competition_supports(question, topic, row, event, today, *, require_status=None):
    """Look for a result about the right side/edition, rather than an old title in a fresh wrapper."""
    aliases = team_aliases(question) or team_aliases(topic) or (topic,)
    if not dated_recent(row.event_date or row.date, today) or not game_matches(
        question, row.title + " " + row.summary[:350]
    ):
        return False
    title = row.title
    qualifier = edition_qualifier(question)
    requested = edition_cities(question + " " + event)
    if requested and edition_cities(title) and not requested & edition_cities(title):
        return False
    if re.search(r"往届|上届|上次|回顾|去年|回忆|retrospective|last year's", title, re.I):
        return False
    # Only consider a bounded passage tying the team and competition to the claim.
    for piece in re.split(r"[\n。!?！？]+", row.summary + "\n" + row.text):
        for i in range(0, len(piece), 350):
            span = title[:160] + " " + piece[max(0, i - 60) : i + 350]
            if not any(mentions(span, a) for a in aliases) or not game_matches(question, span):
                continue
            if qualifier and not requested and qualifier.casefold() not in span.casefold():
                continue
            span_years = set(re.findall(r"(?<!\d)20\d\d(?!\d)", span))
            if span_years and not span_years & {
                str(today.year),
                str((today - timedelta(days=_RECENT_DAYS)).year),
            }:
                continue
            if requested and not requested & edition_cities(span):
                continue
            if MAJOR.search(question) and not MAJOR.search(span):
                continue
            if cs_question(question) and not (
                CS_DOMAIN.search(span)
                or MAJOR.search(span)
                and (edition_cities(span) or re.search(r"瑞士轮|Swiss|PGL|IEM|BLAST", span, re.I))
            ):
                continue
            if re.search(r"上届|去年|曾在|回顾|last year|previous major", span, re.I):
                continue
            month_mentions = {int(m) for m in re.findall(r"(?<!\d)(1[0-2]|0?[1-9])\s*月", span)}
            month_mentions |= {
                n
                for n, word in enumerate(
                    (
                        "January February March April May June July August September October November December"
                    ).split(),
                    1,
                )
                if re.search(r"\b" + word + r"\b", span, re.I)
            }
            if month_mentions and not month_mentions & {
                today.month,
                (today - timedelta(days=_RECENT_DAYS)).month,
            }:
                continue
            if event and not requested:
                names = [
                    t
                    for t in re.findall(r"[a-z]{3,}", event.casefold())
                    if t not in {"pgl", "major", "the", "stage", "iem", "season"}
                ]
                if names and not all(mentions(span, n) for n in names):
                    continue
            if re.search(
                r"是否|能否|会不会|或将|有望|面临淘汰|淘汰边缘|if .*eliminat|could be eliminated|"
                r"loser (?:is|will be) eliminated|elimination match",
                span,
                re.I,
            ) and not re.search(
                r"已出局|已被淘汰|遭淘汰|战胜|不敌|落败|击败|赢下|los[st]+ to|beat |won ", span, re.I
            ):
                continue
            status = team_status(span, aliases)
            if status and (not require_status or status == require_status):
                return True
            if require_status:
                continue
            if not re.search(r"夺冠|卫冕|出局|晋级|淘汰|还有.{0,4}希望", question):
                if re.search(
                    r"(?:击败|不敌|战胜|连胜|连败|\bwon\b|\blost\b|defeated).{0,45}|"
                    r"\b[0-3]\s*[-–:]\s*[0-3]\b",
                    span,
                    re.I,
                ):
                    return True
    return False
