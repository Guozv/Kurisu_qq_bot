"""Conservative source-local date parsing and plain-text Tibo notifications."""

import re
import unicodedata
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

BEIJING = ZoneInfo("Asia/Shanghai")
KINDS = {"usage_reset": "额度重置", "banked_reset": "重置次数发放", "feature_release": "新功能上线"}
_ZONES = {
    "PST": (timezone(timedelta(hours=-8)), "太平洋标准时间"),
    "PDT": (timezone(timedelta(hours=-7)), "太平洋夏令时间"),
    "PT": (ZoneInfo("America/Los_Angeles"), "太平洋时间"),
    "EST": (timezone(timedelta(hours=-5)), "美国东部标准时间"),
    "EDT": (timezone(timedelta(hours=-4)), "美国东部夏令时间"),
    "ET": (ZoneInfo("America/New_York"), "美国东部时间"),
    "JST": (timezone(timedelta(hours=9)), "日本时间"),
    "UTC": (timezone.utc, "协调世界时"),
    "GMT": (timezone.utc, "格林尼治时间"),
    "北京时间": (BEIJING, "北京时间"),
}
_ZONE = re.compile(
    r"北京时间|(?<![a-z.-])(?:PST|PDT|PT|EST|EDT|ET|JST|CST|CDT|CT|IST|BST|CET|CEST|MST|MDT|MT|"
    r"(?:Pacific|Eastern)(?:(?: Standard| Daylight)? Time)?|"
    r"(?:UTC|GMT)(?:\s*[+−-]\s*\d{1,2}(?::?\d{2})?)?)(?![a-z0-9])|(?<=\d)Z\b",
    re.I,
)
_MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
_MONTH = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|"
    r"aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?"
)
_DATE = re.compile(
    rf"(?<![\d-])(?:"
    rf"(?P<iso>20\d\d[-/]\d{{1,2}}[-/]\d{{1,2}})|"
    rf"(?P<zh>(?:20\d\d年)?\d{{1,2}}月\d{{1,2}}[日号])|"
    rf"(?P<slash>\d{{1,2}}/\d{{1,2}}(?:/20\d\d)?)|"
    rf"(?:(?<![a-z])(?P<month>{_MONTH})\s+(?P<day>\d{{1,2}})(?:st|nd|rd|th)?|"
    rf"(?P<first_day>\d{{1,2}})(?:st|nd|rd|th)?\s+(?P<last_month>{_MONTH}))"
    rf"(?:,?\s+(?P<year>20\d\d))?)(?![\d/])",
    re.I,
)
_RELATIVE = re.compile(r"\b(?:today|tonight|tomorrow|yesterday)\b|[今明昨][天日早晚夜]|后[天日]", re.I)
_CLOCK = re.compile(
    r"(?<![\d:])(\d{1,2})(?::(\d\d))?\s*([ap])\.?m\b\.?|(?<![\d:])(\d{1,2}):(\d\d)(?![:\d])", re.I
)
_VAGUE_DATE = re.compile(
    r"\b(?:(?:mon|tue|wed|thu|fri|sat|sun)(?:day|sday|nesday|rsday|urday)?|"
    r"next (?:week|month|year)|later this week|weekend|eod|midnight|noon|day after tomorrow|day before yesterday|"
    r"\d+(?:st|nd|rd|th)|days?|weeks?|months?)\b|\d[/-]\d|\d月|周[一二三四五六日天]",
    re.I,
)


def beijing_stamp(stamp):
    return datetime.fromtimestamp(stamp, BEIJING).strftime("%Y-%m-%d %H:%M") + "（北京时间）"


def has_time_expression(text):
    """Detect stray dates, wall-clock times and zones in a model-generated sentence."""
    text = re.sub(r"\d{1,2}月\d{1,2}[日号](?:截止|到期)?（原文未注明时区）", "", text)
    return bool(
        _ZONE.search(text)
        or _DATE.search(text)
        or _RELATIVE.search(text)
        or _CLOCK.search(text)
        or re.search(r"(?<![.\d])\d{1,2}[点时](?!长|间|限|数|段|区)", text)
    )


def _zone(phrase):
    matches = list(_ZONE.finditer(phrase))
    if not matches:
        return None, "原文未注明时区", phrase
    if len(matches) > 1:
        raise ValueError("multiple time zones")
    match = matches[0]
    name = match[0].upper()
    remainder = phrase[: match.start()] + " " + phrase[match.end() :]
    if name in {"PACIFIC", "EASTERN"}:
        name += " TIME"
    if name.endswith(" TIME"):
        name = "".join(word[0] for word in name.split())
    if name == "Z":
        name = "UTC"
    if offset := re.fullmatch(r"(?:UTC|GMT)\s*([+−-])\s*(\d{1,2})(?::?(\d{2}))?", name):
        hours, minutes = int(offset[2]), int(offset[3] or 0)
        if minutes > 59 or hours * 60 + minutes > 14 * 60 or re.match(r":\d", phrase[match.end() :]):
            raise ValueError("invalid offset")
        delta = timedelta(hours=hours, minutes=minutes) * (1 if offset[1] == "+" else -1)
        return timezone(delta), f"世界时{offset[1]}{hours:02}:{minutes:02}", remainder
    if name not in _ZONES or re.match(r"\s*(?:[+−-]\s*\d|:\d)", phrase[match.end() :]):
        raise ValueError("ambiguous time zone")
    return *_ZONES[name], remainder


def _date_parts(match):
    """A zero year means the source only specified the month and day."""
    if match["iso"] or match["zh"]:
        parts = [int(part) for part in re.findall(r"\d+", match[0])]
        return parts if len(parts) == 3 else [0, *parts]
    if match["slash"]:
        month, day, *years = map(int, match[0].split("/"))
        if day <= 12 and month != day:
            raise ValueError("ambiguous numeric date")
        return years[0] if years else 0, month, day
    month = _MONTHS.index((match["month"] or match["last_month"])[:3].lower()) + 1
    return int(match["year"] or 0), month, int(match["day"] or match["first_day"])


def _prefix(phrase):
    if re.search(r"\bby\b|不晚于|之前", phrase, re.I):
        return "不晚于 "
    if re.search(r"\b(?:around|about|approximately)\b|约", phrase, re.I):
        return "约 "
    if re.search(r"\b(?:until|through)\b|截至", phrase, re.I):
        return "截至 "
    if re.search(r"\bbefore\b", phrase, re.I):
        return "早于 "
    if re.search(r"\bafter\b", phrase, re.I):
        return "晚于 "
    return ""


def _parse_time(phrase, published_at, future, *, allow_day):
    zone, zone_label, text = _zone(phrase)
    dates = list(_DATE.finditer(text))
    relative = _RELATIVE.findall(text.lower())
    if len(dates) + len(relative) > 1:
        return ""
    text = _DATE.sub(" ", text)
    clocks = list(_CLOCK.finditer(text))
    if dates:
        year, month, day = _date_parts(dates[0])
        if allow_day and not clocks and not re.search(r"\d:|\d点|\d时", text):
            date(year or 2000, month, day)  # Validate without inventing a year or end-of-day time.
            rendered = (f"{year}年" if year else "") + f"{month}月{day}日"
            return f"{_prefix(phrase)}{rendered}（{zone_label}）"
    if not zone or len(clocks) != 1:
        return ""
    clock = clocks[0]
    if re.search(r"\d\s*(?:[-–—]|to|and|or)\s*$", text[: clock.start()], re.I):
        return ""
    hour, minute = int(clock[1] or clock[4]), int(clock[2] or clock[5] or 0)
    if clock[3]:
        if not 1 <= hour <= 12:
            return ""
        hour = hour % 12 + (12 if clock[3].lower() == "p" else 0)
    posted = datetime.fromtimestamp(published_at, zone) if published_at is not None else None
    inferred = not dates and not relative
    if dates:
        if not year:
            if not posted:
                return ""
            year = posted.year
            if future and (month, day) < (posted.month, posted.day):
                return ""
        local_day = date(year, month, day)
    elif not posted or _VAGUE_DATE.search(text):
        return ""
    elif relative:
        offsets = {"tomorrow": 1, "yesterday": -1, "明": 1, "后": 2, "昨": -1}
        token = relative[0]
        local_day = posted.date() + timedelta(days=offsets.get(token if token.isascii() else token[0], 0))
    elif future is True:
        local_day = posted.date()
    else:
        return ""
    wall = datetime.combine(local_day, time(hour, minute))
    local = wall.replace(tzinfo=zone)
    # Skip both missing and repeated wall times at a DST transition.
    if (
        local.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None) != wall
        or local.utcoffset() != local.replace(fold=1).utcoffset()
    ):
        return ""
    if inferred and local < posted:
        return ""
    result = _prefix(phrase) + beijing_stamp(local.timestamp())
    return result + "（日期按发帖当地推算）" if inferred else result


def event_time_beijing(phrase, published_at, *, future=False):
    """Only a unique instant can be shown as a Beijing time."""
    try:
        return _parse_time(phrase, published_at, future, allow_day=False) if phrase else ""
    except (ValueError, OverflowError, OSError):
        return ""


_UNITS = {
    "second": "秒",
    "sec": "秒",
    "minute": "分钟",
    "min": "分钟",
    "hour": "小时",
    "hr": "小时",
    "day": "天",
    "week": "周",
    "month": "个月",
    "year": "年",
}
_DURATION = re.compile(
    rf"\b(\d+(?:\.\d+)?(?:\s*(?:[-–—]|to)\s*\d+(?:\.\d+)?)?|a few|few|several|an?|one)\s*({'|'.join(_UNITS)})s?\b",
    re.I,
)


def timing_text(phrase, published_at, *, future=False):
    """Render an instant, calendar deadline or duration without inventing precision."""
    if not phrase:
        return ""
    try:
        result = _parse_time(phrase, published_at, future, allow_day=True)
    except (ValueError, OverflowError, OSError):
        return ""
    if result:
        return result
    durations = list(_DURATION.finditer(phrase.lower()))
    if len(durations) == 1 and not _CLOCK.search(phrase):
        match = durations[0]
        count = {"a few": "几", "few": "几", "several": "几", "a": "1", "an": "1", "one": "1"}.get(
            match[1], match[1]
        )
        value = re.sub(r"\s*to\s*", "–", count) + _UNITS[match[2]]
        if re.search(r"\b(?:within|next)\b", phrase, re.I):
            return value + "内"
        if re.search(r"\bup to\b", phrase, re.I):
            return "最长 " + value
        if re.search(r"\bin\b", phrase, re.I):
            return value + "后"
        return _prefix(phrase) + value
    return ""


_CLAUSE = re.compile(r"[\n;!?。；！？]|\.(?=\s|$)|\b(?:and|but|then|while|instead)\b")


def validate_timing_quote(quote: str, source_text: str, published_at, *, future: bool) -> bool:
    """A substring citation must also preserve its source's temporal meaning.

    Retain an explicit but unresolvable clock so the notice can explain the
    uncertainty. Never borrow an adjacent event's time to fill an omission.
    """

    def normalized(text):
        text = unicodedata.normalize("NFKC", text).casefold().strip()
        # Abbreviations inside a date or clock are not sentence boundaries.
        return re.sub(rf"(\b{_MONTH}|[ap]\.m)\.(?=\s+(?:\d|[a-z]{{2,4}}\b))", r"\1", text)

    if not isinstance(quote, str) or not isinstance(source_text, str):
        return False
    quoted, source = normalized(quote), normalized(source_text)
    clocks = _CLOCK.findall(_ZONE.sub(" ", quoted))
    dates = len(_DATE.findall(quoted)) + len(_RELATIVE.findall(quoted))
    if len(clocks) > 1 or dates > 1 or ((clocks or dates) and _DURATION.search(quoted)):
        return False
    when = timing_text(quoted, published_at, future=future)
    if not clocks and not when:
        return False
    # A repeated time needs enough quoted context to identify its own event.
    pattern = r"\s+".join(re.escape(word) for word in quoted.split())
    matches = list(re.finditer(pattern, source))
    if len(matches) != 1:
        return False
    start, end = matches[0].span()
    for token_type in (_ZONE, _DATE, _CLOCK, _DURATION):
        for token in token_type.finditer(source):
            stop = token.end() - int(token[0].endswith("."))
            if token.start() < start < stop or token.start() < end < stop:
                return False

    left = _CLAUSE.split(source[:start])[-1]
    right = "" if quoted.endswith((".", ";", "!", "?", "。")) else _CLAUSE.split(source[end:], maxsplit=1)[0]
    if not clocks and not _DATE.search(quoted):
        return not re.search(r"\b(?:within|in|up to|next|about|around)\s*$", left)
    if (_prefix(left) and not _prefix(quoted)) or re.search(r"之前|以后", right):
        return False
    for side in (left, right):
        if _RELATIVE.search(side) or _DATE.search(side) or _ZONE.search(side) or _CLOCK.search(side):
            return False
    # In particular, a weekday or a range may disallow day inference.
    if when and clocks:
        context = _DURATION.sub(" ", left + quoted + right)
        return timing_text(context, published_at, future=future) == when
    return True


def _legacy_notice(post, decision):
    heading = "Tibo · " + KINDS[decision["kind"]]
    if decision["phase"] == "scheduled":
        heading += "预告"
    elif decision["phase"] == "rolling_out":
        heading += "（逐步开放）"
    parts = [heading, decision["summary"], "推文时间：" + beijing_stamp(post.published_at)]
    when = event_time_beijing(decision.get("timing_quote", ""), post.published_at)
    if when:
        parts.append("公告所述时间：" + when)
    elif decision["phase"] == "scheduled":
        parts.append("执行时间：未能从原文准确确定北京时间，请以原推文为准。")
    parts.append("原推文：" + post.url)
    return "\n\n".join(parts)


_PHASES = {
    "scheduled": "预告",
    "started": "已开始",
    "rolling_out": "逐步生效",
    "completed": "已完成",
    "live": "已生效",
    "delayed": "已延期",
    "corrected": "更正",
    "cancelled": "已取消",
}
_FEATURE_PHASES = {"rolling_out": "逐步开放", "live": "已上线"}
_EMPTY = {
    "",
    "无",
    "暂无",
    "未知",
    "未提及",
    "未说明",
    "未明确",
    "不适用",
    "n/a",
    "null",
    "-",
    "将在指定时间前完成传播",
}


def _plain(text):
    text = re.sub(r"[\x00-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2066-\u2069]", " ", text)
    text = re.sub(r"https?://[^\s，。；）]+", "", text, flags=re.I)
    text = re.sub(r"\[CQ:[^\]]*\]", "", text, flags=re.I).replace("[", "［")
    text = re.sub(r"^\s*(?:#{1,6}|[-*•])\s+", "", text.replace("**", ""))
    # Clock and zone details come only from the validated source quote.
    if _CLOCK.search(text):
        text = re.sub(r"\b(?:by|around|until|at)\s+(?=\d)", "", text, flags=re.I)
    text = _ZONE.sub("", text)
    text = _CLOCK.sub("", text)
    text = re.sub(r"\b(?:tomorrow|today|tonight|yesterday)\b|（\s*）|\(\s*\)", "", text, flags=re.I)
    text = " ".join(text.split()).strip(" ：")
    return "" if text.rstrip("。").lower() in _EMPTY else text


def _event_lines(event, posted):
    phase = _PHASES[event["phase"]]
    if event["event_type"] == "feature_release":
        phase = _FEATURE_PHASES.get(event["phase"], phase)
    title = _plain(event["headline"]).rstrip("。")
    lines = [f"Tibo · {phase}｜{title}"]
    seen = {title}

    def append(label, values, separator="；"):
        details = []
        for raw in values:
            value = _plain(raw).rstrip("。")
            if not value or value in seen:
                continue
            # Do not hide a shorter, distinct version (e.g. GPT-5 vs GPT-5.1).
            if re.search(r"(?<![\w.-])" + re.escape(value) + r"(?![\w.-])", title, re.ASCII):
                continue
            seen.add(value)
            details.append(value)
        if details:
            lines.append(label + "：" + separator.join(details))

    append("产品", event.get("products", []), "、")
    append("适用范围", event.get("audience", []), "、")
    append("变化", event.get("changes", []))
    hint = _plain(event.get("time_hint", ""))
    for item in event.get("timing", []):
        anchor = posted if item["source"] == "target" else item.get("published_at")
        quote = item["quote"]
        when = timing_text(quote, anchor, future=item.get("future", False))
        if not when and not hint and _CLOCK.search(quote):
            if not _ZONE.search(quote):
                day = timing_text(_CLOCK.sub(" ", quote), anchor) if _DATE.search(quote) else ""
                when = (day or "原文未注明时区") + "，无法确定北京时间"
            else:
                when = "原文的日期或时区不明确，无法确定北京时间"
        if when:
            # Keep bounds ("最长", "内") and dates. A bare duration already
            # in the title is not a second deadline.
            duration = re.sub(r"\s", "", when)
            if re.fullmatch(r"\d+(?:[-–—]\d+)?(?:分钟|小时|天|周|个月|年|秒)", duration):
                title_span = re.sub(r"[–—至到]", "-", re.sub(r"\s", "", title))
                if re.search(r"(?<!\d)" + re.escape(re.sub(r"[–—]", "-", duration)), title_span):
                    continue
            label = _plain(item.get("label", "")) or "时间"
            if any(word in label for word in ("截止", "截至", "有效期至", "到期")):
                when = when.removeprefix("截至 ")
            line = label + "：" + when
            if line not in lines:
                lines.append(line)
    if hint and hint.rstrip("。") not in seen:
        lines.append(hint)
        seen.add(hint.rstrip("。"))
    append("操作", event.get("actions", []))
    append("此前", [event.get("previous", "")])
    # Names, numbers and eligibility restrictions may only occur in background.
    context = event.get("background", [])
    important = [value for value in context if re.search(r"[a-zA-Z0-9]|仅|限|免费|需|不含|除外", value)]
    append("背景", important)
    required = len(lines)
    for detail in context:
        append("背景", [detail])
    return lines[:required], lines[required:]


def format_notice(post, decision):
    if decision.get("version") != 2:
        return _legacy_notice(post, decision)
    blocks = [_event_lines(event, post.published_at) for event in decision["events"]]
    footer = "推文时间：" + beijing_stamp(post.published_at) + "\n原推文：" + post.url
    # Count all events before adding context. Only omit whole background facts;
    # never slice a deadline, a model version or a condition on an action.
    remaining = 800 - len(footer) - sum(len("\n".join(lines)) + 2 for lines, _ in blocks)
    result = []
    for lines, background in blocks:
        for detail in background:
            if len(detail) + 1 <= remaining:
                lines.append(detail)
                remaining -= len(detail) + 1
        result.append("\n".join(lines))
    return "\n\n".join([*result, footer])
