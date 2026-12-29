"""Local group quiz announcements. Only the validated public round snapshot is rendered."""
import json
import logging
from datetime import datetime

from packages.core.napcat import _inline
from packages.core.quiz_rules import BJ, parse_value

KINDS = {"choice": "单选", "number": "猜数字", "time": "猜时刻", "duration": "猜时长"}
EVENTS = {"open": "已开盘", "closed": "已封盘", "settled": "已结算", "cancelled": "已取消"}


def deadline(q):
    if not q["deadline"]:
        return "手动封盘"
    stamp = datetime.fromtimestamp(q["deadline"], BJ)
    return f"{stamp:%Y-%m-%d %H:%M:%S} 封盘（北京时间）"


def example(q):
    if q["kind"] == "choice":
        return "A 100"
    sample = {"number": "1250", "time": "23:42", "duration": "1:35:20"}[q["kind"]]
    value = parse_value(q, sample)[1]
    if q["minimum"] and value < parse_value(q, q["minimum"])[1]:
        sample = q["minimum"]
    if q["maximum"] and value > parse_value(q, q["maximum"])[1]:
        sample = q["maximum"]
    return sample


def rules(q):
    if q["kind"] == "choice":
        return ["选择一项，自定投入，猜中者按投入比例分奖池。", "无人猜中时全额退还。"]
    lines = [f"入场 {q['fee']} 竞猜币，最接近者获胜，并列平分。"]
    if q["kind"] == "number":
        precision = f"最多 {q['precision']} 位小数" if q["precision"] else "只填整数"
        lines.append(precision + (f"  ·  单位为{q['unit']}" if q["unit"] else ""))
    elif q["kind"] == "time":
        lines.extend([f"北京时间  ·  默认日期 {q['date']}", "跨日请按 YYYY-MM-DD HH:MM:SS 填写"])
    else:
        lines.append("按「时:分:秒」或「分:秒」填写")
    if q["minimum"]:
        lines.append(f"下限  {q['minimum']}")
    if q["maximum"]:
        lines.append(f"上限  {q['maximum']}")
    return lines


def answer(q):
    value = q["answer"]
    if q["kind"] == "choice":
        return f"{value}  ·  {q['options'][ord(value) - ord('A')]}"
    if q["kind"] == "time":
        return (value if " " in value else q["date"] + " " + value) + "（北京时间）"
    if q["kind"] == "number" and q["unit"]:
        return f"{value} {q['unit']}"
    return value


def _result(q):
    if not q["count"]:
        return "本期无人参与"
    if not q["winners"]:
        return "无人猜中，已全额退还投入"
    result = f"{q['count']} 人参与  ·  {q['winners']} 人获胜  ·  奖池 {q['pool']} 竞猜币"
    if q["kind"] != "choice":
        result += f"\n最小误差  {q['nearest']}"
    return result


def _text(event, q, *, full):
    heading = f"【竞猜】第 {q['id']} 期{EVENTS[event]} · {q['title']}"
    if event == "closed":
        return heading + f"\n{q['count']} 人参与，奖池 {q['pool']} 竞猜币，等待开奖。"
    if event == "cancelled":
        return heading + ("\n已全额退还投入。" if q["count"] else "")
    if event == "open":
        lines = [heading, deadline(q)]
        if full:
            lines.extend([KINDS[q["kind"]], *rules(q)])
            lines.extend(f"{chr(65+i)}. {option}" for i, option in enumerate(q["options"]))
        sample = example(q)
        lines.append(f"示例  #竞猜 {q['id']} {sample}  或引用本条回复 {sample}")
    else:
        lines = [heading, f"正确答案  {answer(q)}"]
        if full:
            lines.append(_result(q))
            if q["winners"]:
                lines.extend(f"{i}. {entry['name']}  猜 {entry['answer']}  净收益 {entry['net']:+d}"
                             for i, entry in enumerate(q["top"][:3], 1))
        lines.append(f"查看本期  #竞猜 {q['id']}  ·  查看个人  #竞猜 战绩")
    return "\n".join(lines)


def prepare(row):
    """Prepare literal OneBot segments before the final permission and expiry checks."""
    data = json.loads(row["body"])
    event, q = data["event"], data["round"]
    image = None
    if event in {"open", "settled"}:
        try:
            image = render(event, q)
        except Exception:
            logging.getLogger(__name__).warning("Quiz card rendering failed for outbox %s", row["id"])
    text = _text(event, q, full=not image)
    segments = [{"type": "text", "data": {"text": text + ("\n" if image else "")}}]
    if image:
        segments.append({"type": "image", "data": {"file": _inline(image)}})
    return segments


def render(event, q):
    from io import BytesIO

    from PIL import Image, ImageDraw
    from services.steam_notifier.cards import font, wrap

    navy, ink, muted = "#112945", "#162F4B", "#47617B"
    mint, amber = "#73F1CE", "#FFCF71"
    opening = event == "open"
    accent = mint if opening else amber
    image = Image.new("RGB", (960, 3000), "white")
    draw = ImageDraw.Draw(image)

    def label(x, y, text, size, color=ink, *, align="l", bold=False, width=None):
        if width and font(size).getlength(text) > width:
            size = int(size * width / font(size).getlength(text))
        draw.text((x, y), text, fill=color, font=font(size), anchor=align + "m",
                  stroke_width=int(bold), stroke_fill=color)

    def block(x, y, value, size, color=ink, *, bold=False):
        step = size + 18
        for line in value.splitlines():
            for chunk in wrap(line, 960 - 2*x, font(size), limit=8):
                label(x, y + step//2, chunk, size, color, bold=bold)
                y += step
        return y

    title = wrap(q["title"], 856, font(49), limit=8)
    y = 136 + len(title) * 68
    draw.rectangle((0, 0, 960, y), fill=navy)
    # A small archery target marks the round, with a separate colour for results.
    for radius in (27, 16):
        draw.ellipse((78-radius, 64-radius, 78+radius, 64+radius), outline=accent, width=4)
    draw.line((78, 64, 109, 33), fill=accent, width=5)
    draw.polygon([(94, 48), (97, 34), (113, 29), (108, 46)], fill=accent)
    label(126, 63, f"群竞猜   /   第 {q['id']} 期", 33, "white", bold=True, width=472)
    label(738, 63, KINDS[q["kind"]], 32, accent, align="r")
    draw.rounded_rectangle((769, 34, 908, 94), 30, fill=accent)
    label(839, 63, "已开盘" if opening else "已结算", 31, navy, align="m", bold=True)
    for i, line in enumerate(title):
        label(52, 141 + i * 68, line, 49, "white", bold=True)

    if opening:
        draw.rectangle((0, y, 960, y+82), fill="#DDF8F0")
        label(52, y+39, deadline(q), 34, "#096452", bold=True)
        y = block(52, y+109, "\n".join(rules(q)), 35) + 24
        for i, option in enumerate(q["options"]):
            lines = wrap(option, 732, font(37))
            height = 38 + len(lines)*50
            draw.rounded_rectangle((52, y, 908, y+height), 19, fill="#EFF4F8")
            draw.rounded_rectangle((69, y+16, 125, y+72), 14, fill=navy)
            label(97, y+43, chr(65+i), 32, mint, align="m", bold=True)
            for j, line in enumerate(lines):
                label(151, y+43+j*50, line, 37)
            y += height + 14
        sample = example(q)
        y += 12
        draw.rounded_rectangle((52, y, 908, y+200), 25, fill=navy)
        label(86, y+40, "参与示例", 30, mint, bold=True)
        label(86, y+98, f"#竞猜 {q['id']} {sample}", 46, "white", bold=True, width=786)
        label(86, y+158, f"也可引用本条消息，回复  {sample}", 32, "#D0E3F2", width=786)
        y += 200
    else:
        label(52, y+59, "正确答案", 32, muted)
        y = block(52, y+93, answer(q), 44, "#006D5C", bold=True) + 20
        y = block(52, y, _result(q), 34) + 32
        if q["winners"] and q["top"]:
            draw.rectangle((0, y, 960, y+76), fill="#EFF4F8")
            label(52, y+37, "本期净收益榜", 32, bold=True)
            label(908, y+37, "净收益（竞猜币）", 30, muted, align="r")
            y += 76
            for i, entry in enumerate(q["top"][:3]):
                draw.ellipse((52, y+29, 116, y+93), fill=(amber, "#D7E4EE", "#F4D8C3")[i])
                label(84, y+59, str(i+1), 35, align="m", bold=True)
                label(142, y+36, wrap(entry["name"], 455, font(37), 1)[0], 37, bold=True)
                label(142, y+84, f"猜  {entry['answer']}", 29, muted)
                net = entry["net"]
                label(908, y+59, f"{net:+d}", 40, "#006D5C" if net > 0 else muted, align="r", bold=True, width=285)
                y += 122
                draw.line((52, y, 908, y), fill="#D6E0EB", width=2)
        label(52, y+61, f"本期详情  #竞猜 {q['id']}", 31, muted, width=495)
        label(908, y+61, "个人记录  #竞猜 战绩", 31, muted, align="r")
        y += 78

    output = BytesIO()
    image.crop((0, 0, 960, y+48)).save(output, "PNG")
    return output.getvalue()
