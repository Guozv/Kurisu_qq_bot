"""Exact, deterministic rules for the group guessing game. No model or network calls."""
from datetime import date, datetime, timezone, timedelta
from decimal import Decimal
import re
import unicodedata

BJ = timezone(timedelta(hours=8))
KINDS = ("choice", "number", "time", "duration")
FIELDS = {"title", "kind", "fee", "unit", "precision", "options", "minimum", "maximum", "date", "deadline"}


class QuizError(ValueError):
    def __init__(self, message, status=422):
        super().__init__(message)
        self.status = status


def draft_day(value, now):
    offsets = {"": 0, "今天": 0, "今晚": 0, "明天": 1, "明晚": 1, "后天": 2}
    if value in offsets:
        return (now + timedelta(days=offsets[value])).date()
    return datetime.strptime(value, "%Y-%m-%d").date()


def draft_deadline(value, now):
    if value in {"无", "取消", "手动", "关闭"}:
        return 0
    match = re.fullmatch(r"(.*?)([0-9]{1,2}:[0-9]{2}(?::[0-9]{2})?)", value.replace("：", ":"))
    if not match:
        raise QuizError("截止时间请写 明天 20:00 或 YYYY-MM-DD HH:MM（北京时间）。")
    day = draft_day(match[1].strip(), now)
    clock = datetime.strptime(match[2], "%H:%M:%S" if match[2].count(":") == 2 else "%H:%M")
    return int(datetime.combine(day, clock.time(), BJ).timestamp())


def integer(value, label="编号", *, low=1, high=2**63 - 1):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,19}", value):
        value = int(value)
    if type(value) is not int or not low <= value <= high:
        raise QuizError(f"{label}应为范围内的整数。")
    return value


def text(value, max_len, label, *, optional=False):
    if not isinstance(value, str) or not (int(not optional) <= len(value.strip()) <= max_len):
        raise QuizError(f"{label}请填写{0 if optional else 1}～{max_len}个字。")
    if any(unicodedata.category(ch) in {"Cc", "Cs", "Zl", "Zp"} or ch in "\u202a\u202b\u202d\u202e\u2066\u2067\u2068"
           for ch in value) or "[cq:" in value.casefold():
        raise QuizError(f"{label}仅允许单行普通文字。")
    return value.strip()


def _duration(seconds):
    return f"{seconds//3600}:{seconds//60%60:02}:{seconds%60:02}"


def distance_text(rules, diff):
    if rules["kind"] == "number":
        places = rules["precision"]
        return f"{Decimal(diff).scaleb(-places):.{places}f}"
    return _duration(diff)


def parse_value(rules, raw):
    """Return canonical display text and integer comparison units."""
    value = text(raw, 40, "答案")
    kind = rules["kind"]
    if kind == "choice":
        if not re.fullmatch("[A-Ha-h]", value) or ord(value.upper()) - 65 >= len(rules["options"]):
            raise QuizError("请填写本题对应的选项字母。")
        return value.upper(), ord(value.upper()) - 65
    if kind == "number":
        p = rules["precision"]
        if not re.fullmatch(r"[+-]?[0-9]{1,15}(?:\.[0-9]{1,4})?", value) or len(value.partition(".")[2]) > p:
            raise QuizError(f"请填写普通数字，最多 15 位整数、{p} 位小数。")
        units = int(Decimal(value).scaleb(p))
        return distance_text(rules, units), units
    if kind == "time":
        match = re.fullmatch(r"(?:(\d{4}-\d{2}-\d{2})[ T])?(\d{1,2}:\d{2})(:\d{2})?", value)
        if match:
            try:
                instant = datetime.fromisoformat((match[1] or rules["date"]) + "T" + match[2].zfill(5) +
                                                 (match[3] or ":00")).replace(tzinfo=BJ)
                return instant.replace(tzinfo=None).isoformat(" ", timespec="seconds"), int(instant.timestamp())
            except (OverflowError, ValueError):
                pass
        raise QuizError("请按北京时间填写 HH:MM、HH:MM:SS 或 YYYY-MM-DD HH:MM:SS，跨日请带日期。")
    match = re.fullmatch(r"(?:(\d{1,7}):)?(\d{1,7}):([0-5]\d)", value)
    if not match or (match[1] and int(match[2]) > 59):
        raise QuizError("请按 H:MM:SS 或 M:SS 填写时长。")
    seconds = int(match[1] or 0) * 3600 + int(match[2]) * 60 + int(match[3])
    return _duration(seconds), seconds


def checked_answer(rules, raw):
    display, value = parse_value(rules, raw)
    if ((rules["minimum"] and value < parse_value(rules, rules["minimum"])[1])
            or (rules["maximum"] and value > parse_value(rules, rules["maximum"])[1])):
        raise QuizError("答案超出本题范围，请查看题目要求。")
    return display


def normalize(payload, now):
    kind = payload.get("kind")
    if kind not in KINDS or set(payload) - FIELDS - {"id", "version"}:
        raise QuizError("题型或出题参数无效。")
    end = payload.get("deadline", 0)
    if type(end) is float and end.is_integer():
        end = int(end)
    end = integer(end, "封盘时间", low=0, high=253402271999)
    if end and end <= now:
        raise QuizError("请设置未来的封盘时间。")
    rules = dict(kind=kind, title=text(payload.get("title"), 80, "题目"), options=[], date="",
                 fee=0, unit="", precision=0, minimum="", maximum="", deadline=end)
    if kind == "choice":
        opts = payload.get("options")
        if not isinstance(opts, list) or not 2 <= len(opts) <= 8:
            raise QuizError("选择题请提供 2～8 个选项。")
        rules["options"] = [text(v, 30, "选项") for v in opts]
        if len(set(v.casefold() for v in rules["options"])) != len(opts):
            raise QuizError("选项不能重复。")
        return rules
    rules["fee"] = integer(payload.get("fee", 100), "入场费")
    if kind == "number":
        rules["unit"] = text(payload.get("unit", ""), 10, "单位", optional=True)
        rules["precision"] = integer(payload.get("precision", 0), "小数位数", low=0, high=4)
    if kind == "time":
        day = payload.get("date") or datetime.fromtimestamp(now, BJ).date().isoformat()
        try:
            if date.fromisoformat(day).isoformat() != day:
                raise ValueError
        except (ValueError, TypeError):
            raise QuizError("请填写有效的基准日期 YYYY-MM-DD。") from None
        rules["date"] = day
    for key in ("minimum", "maximum"):
        if payload.get(key) not in (None, ""):
            rules[key] = parse_value(rules, payload[key])[0]
    if rules["minimum"] and rules["maximum"]:
        if parse_value(rules, rules["minimum"])[1] > parse_value(rules, rules["maximum"])[1]:
            raise QuizError("下限不能高于上限。")
    return rules


def outcome(rules, raw, entries):
    """Split the entire pot, with submission order as the stable tie-break for remainders."""
    answer, target = parse_value(rules, raw)
    exact = rules["kind"] == "choice"
    distances = [abs(parse_value(rules, row["answer"])[1] - target) for row in entries]
    best = min(distances, default=None)
    winners = [i for i, d in enumerate(distances) if d == (0 if exact else best)]
    pool = sum(r["amount"] for r in entries)
    weight = sum(entries[i]["amount"] for i in winners)
    payouts = [0] * len(entries)
    if not winners:
        payouts = [r["amount"] for r in entries]
    else:
        residual = {}
        for i in winners:
            payouts[i], residual[i] = divmod(pool * entries[i]["amount"], weight)
        for i in sorted(winners, key=lambda k: -residual[k])[:pool - sum(payouts)]:
            payouts[i] += 1
    rows = []
    for row, d, payout in zip(entries, distances, payouts, strict=True):
        rows.append(dict(uid=str(row["uid"]), name=row["name"], answer=row["answer"], amount=row["amount"],
                         payout=payout, net=payout-row["amount"], winner=d == (0 if exact else best),
                         distance="" if exact else distance_text(rules, d)))
    return dict(answer=answer, entries=rows, pool=pool, winners=len(winners),
                nearest="" if exact or best is None else distance_text(rules, best))
