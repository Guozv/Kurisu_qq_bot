"""Parse #竞猜 command fields and validate owner-selected draft data."""
import re
from datetime import datetime

from packages.core.quiz_rules import BJ, QuizError, draft_day, draft_deadline


KINDS = {"选择": "choice", "数字": "number", "时刻": "time", "时长": "duration"}
FIELDS = {"题目": "title", "入场": "fee", "入场费": "fee", "单位": "unit", "精度": "precision",
          "最小": "minimum", "最大": "maximum", "日期": "date", "截止": "deadline"}
CLOCK = r"(?:今[天晚]|明[天晚]|后天|[0-9]{4}-[0-9]{2}-[0-9]{2})?\s*[0-9]{1,2}[:：][0-9]{2}(?:[:：][0-9]{2})?"
FIELD = re.compile(r"(" + "|".join((*FIELDS, "范围")) + r")(?:\s*[:：=]\s*|\s+)(.+)")


def _rule(payload, part, now):
    match = FIELD.fullmatch(part)
    if not match:
        raise QuizError("请用 | 分隔规则，例如 入场 100 | 精度 1 | 截止 明天 20:00。")
    key, value = match.groups()
    if ((key not in {"题目", "截止"} and payload["kind"] == "choice")
            or (key in {"单位", "精度"} and payload["kind"] != "number")
            or (key == "日期" and payload["kind"] != "time")):
        raise QuizError(f"当前题型不支持设置{key}。")
    if key == "范围":
        payload["minimum"], payload["maximum"] = re.split(r"\s*[~～至]\s*|\s+", value)
        return
    if key == "截止":
        value = draft_deadline(value, now)
    if key == "日期":
        value = draft_day(value, now).isoformat()
    if key in {"入场", "入场费", "精度"}:
        if not re.fullmatch("[0-9]{1,10}", value):
            raise QuizError("入场费和精度请填写整数。")
        value = int(value)
    payload[FIELDS[key]] = value


def _question(title, options):
    match = re.match(r"(选择|数字|时刻|时长)题?[\s，,:：]+", title)
    if match:
        title, kind = title[match.end():], KINDS[match[1]]
    elif options or "还是" in title or "选项" in title:
        kind = "choice"
    elif re.search("几点|何时|什么时间|什么时候", title):
        kind = "time"
    elif re.search("多久|用时|多长时间", title):
        kind = "duration"
    elif re.search("多少|几人|几个|数值", title):
        kind = "number"
    else:
        raise QuizError("请说明题型，例如 #竞猜 出题 选择 今晚谁赢 | NAVI | Vitality。")
    payload = {"kind": kind, "title": title}
    if kind == "choice":
        if not options:
            parts = re.split(r"[?？，,：:]\s*|\s+选项[是为]?\s*", title, maxsplit=1)
            if len(parts) == 2:
                payload["title"] = parts[0]
                choices = re.sub(r"^选项[是为:：]?\s*", "", parts[1])
                options = re.split(r"\s*(?:还是|、|，|,)\s*", choices.rstrip("？?。"))
        if len(options) < 2:
            raise QuizError("请给出至少两个选项，例如 今晚谁赢 | NAVI | Vitality。")
        payload["options"] = options
    elif options:
        raise QuizError("仅选择题可以添加选项。")
    return payload


def draft(body, current=None):
    now = datetime.now(BJ)
    # Accept a trailing spoken deadline while preserving all other question text.
    body = re.sub(r"[，,\s]+(" + CLOCK + r")\s*(?:截止|封盘)[。.]?$", r" | 截止 \1", body)
    body = re.sub(r"[，,]\s*(截止|入场费?|精度|日期|单位|范围)\s*[:：]?\s*", r" | \1 ", body)
    parts = [s.strip() for s in re.split("[|｜]", body)]
    if current is None:
        title = parts.pop(0)
        rule_start = next((i for i, part in enumerate(parts) if FIELD.fullmatch(part)), len(parts))
        payload = _question(title, parts[:rule_start])
        parts = parts[rule_start:]
    else:
        keys = ["id", "version", "kind", "title", "deadline"]
        if current["kind"] == "choice":
            keys.append("options")
        else:
            keys += ["fee", "minimum", "maximum"]
            if current["kind"] == "time":
                keys.append("date")
            if current["kind"] == "number":
                keys += ["unit", "precision"]
        payload = {k: current[k] for k in keys}
    for part in parts:
        _rule(payload, part, now)
    return payload
