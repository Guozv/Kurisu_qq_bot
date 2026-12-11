"""The six-column Steam CN price sheet and its accessible text equivalent."""
from datetime import datetime
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw, ImageFont

from .pricing import money

FONT = Path(__file__).parent / "assets" / "NotoSansCJKsc-Regular.otf"
ZONE = ZoneInfo("Asia/Shanghai")
WIDTH = 1680
COLS = (277, 260, 436, 235, 253, 219)
BLACK = "#162631"


@lru_cache(maxsize=12)
def font(size):
    return ImageFont.truetype(str(FONT), size)


def check_font():
    face = font(32)
    missing = bytes(face.getmask("\U0010ffff"))
    for char in "中文史低价好评如潮抢先体验截止平款":
        if bytes(face.getmask(char)) == missing:
            raise ValueError(f"Font lacks {char}")


def deadline(game):
    stamp = game.get("expiry")
    return datetime.fromtimestamp(stamp, ZONE).strftime("%m月%d日 %H:%M") if stamp else "未公布"


def rating(game):
    count = game.get("review_count", 0)
    return f"{game['positive'] / count:.0%}" if count else "待核"


def volume(count):
    return f"{count / 10000:.1f}万评" if count >= 10000 else f"{count:,}评"


def price_label(g):
    label = g.get("low_label", "待核")
    low = g.get("historical_low")
    return f"{label} {money(low)}" if low is not None else label


def short_detail(g, now):
    fresh = g.get("price") is not None and now < g.get("valid_until", 0)
    quote = f"{money(g['price'])}（原 {money(g['regular'])}，-{g['discount']}%）" if fresh else "报价待刷新"
    low = g.get("historical_low")
    delta = f" · 距史低 {money(max(0, g['price'] - low))}" if fresh and low is not None else ""
    low_text = price_label(g) if fresh else (f"上次记录 {money(low)}" if low is not None else "待核")
    reviews = f"{rating(g)} · {volume(g['review_count'])}" if g.get("review_count") else "待核"
    return (f"{g['title']} ｜国区 {quote}\n{low_text}{delta} ｜好评 {reviews} "
            f"｜截止 {deadline(g)}（北京时间）\n"
            f"https://store.steampowered.com/app/{g['appid']}/  ·  https://steamdb.info/app/{g['appid']}/")


def summary(title, games, page, pages, total):
    top = "　".join(f"{n}. {g['title']} {money(g['price'])}" for n, g in enumerate(games[:3], 1))
    return (f"{title}｜本期 {len(games)} 款 · 第 {page}/{pages} 页（共 {total} 款）\n{top}\n"
            "#steam 详情 1　#steam 下一页　#steam 文字")


def text_page(title, games, page, pages):
    rows = [f"{n}. {g['title']}　{money(g['price'])}　-{g['discount']}%　{price_label(g)}　"
            f"好评 {rating(g)}" for n, g in enumerate(games, 1)]
    return "\n".join([f"{title}｜第 {page}/{pages} 页", *rows, "#steam 详情 1　#steam 下一页"])


def wrap(value, width, face, limit=3):
    lines, line = [], ""
    for char in str(value):
        if line and face.getlength(line + char) > width:
            lines.append(line.strip())
            line = ""
            if len(lines) == limit:
                last = lines[-1]
                while last and face.getlength(last + "…") > width:
                    last = last[:-1]
                lines[-1] = last + "…"
                return lines
        line += char
    if line.strip():
        lines.append(line.strip())
    return lines or ["—"]


def render(title, games, published, page=1, pages=1):
    if not 1 <= len(games) <= 16:
        raise ValueError("Steam sheet requires 1–16 games")
    header, headings, row_h, footer = 108, 67, 145, 58
    height = header + headings + row_h * len(games) + footer
    im = Image.new("RGB", (WIDTH, height), "#FFFFFF")
    draw = ImageDraw.Draw(im)
    draw.rectangle((0, 0, WIDTH, header + headings - 1), fill="#263E4B")
    draw.text((24, 12), title, font=font(44), fill="white")
    stamp = datetime.fromtimestamp(published, ZONE).strftime("%Y-%m-%d %H:%M")
    draw.text((26, 72), f"{stamp} 北京时间   /   {len(games)} 款   /   第 {page} 页",
              font=font(21), fill="#D8E6E9")
    x = 0
    for name, width in zip(("游戏 / 商店名", "英文名", "国区价格 · 史低 · 截止", "游戏类型",
                            "玩家好评", "发行日期"), COLS, strict=True):
        draw.text((x + 16, header + 13), name, font=font(28), fill="white")
        x += width
    y = header + headings
    for n, g in enumerate(games, 1):
        x = 0
        name = g["title"]
        english = g.get("english") or "待核"
        groups = [wrap(f"{n:02d}  {name}", COLS[0] - 32, font(28)),
                  wrap("同左" if english == name else english, COLS[1] - 32, font(26)),
                  [f"现 {money(g['price'])}   原 {money(g['regular'])}",
                   f"-{g['discount']}%   {price_label(g)}", "截止 " + deadline(g)],
                  list(g.get("tags") or ["待核"])[:3],
                  [g.get("grade") or "好评率", f"{rating(g)} · {volume(g['review_count'])}"],
                  [g.get("release_date") or "待公布"] + (["抢先体验"] if g.get("early_access") else [])]
        for col, (width, lines) in enumerate(zip(COLS, groups, strict=True)):
            fill = ("#DDF3E6" if n % 2 else "#D5ECDD") if col == 2 else ("#FFFFFF" if n % 2 else "#F1F4F5")
            draw.rectangle((x, y, x + width - 1, y + row_h - 1), fill=fill)
            draw.line((x, y, x, y + row_h), fill="#D6E0DF")
            top = y + (row_h - 38 * len(lines)) // 2
            for idx, line in enumerate(lines):
                size = (28 if col == 0 else 26) if col != 2 else (30 if idx == 0 else 24)
                while size > 19 and font(size).getlength(line) > width - 32:
                    size -= 1
                line = wrap(line, width - 32, font(size), 1)[0]
                draw.text((x + 16, top + 38 * idx), line, font=font(size),
                          fill="#145C39" if col == 2 else BLACK, anchor="lt")
            x += width
        y += row_h
    draw.text((20, y + 12), "价格与口碑：Steam 国区    历史低价：IsThereAnyDeal · Steam 单店    截止时间：北京时间",
              font=font(22), fill="#344D57")
    buffer = BytesIO()
    im.convert("P", palette=Image.Palette.ADAPTIVE, colors=128).save(buffer, "PNG", optimize=True)
    data = buffer.getvalue()
    if len(data) > 4 * 1024 * 1024:
        raise ValueError("Steam sheet exceeds image budget")
    return data
