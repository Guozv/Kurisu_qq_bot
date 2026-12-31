"""Visual subjects and structure checks for the opt-in portrait lane.

An intake hint can request a second look. It never authorizes a delivery.
No raw message text is used to infer someone's age or permission to share.
"""

from __future__ import annotations

import re
import unicodedata

from .relay_topics import eligible

PORTRAIT_CATEGORIES = ("成人Cosplay", "公开成人写真")
PENDING_PORTRAIT = "写真待核"
ART_SUBJECTS = ("二次元插画", *PORTRAIT_CATEGORIES, PENDING_PORTRAIT, "其他")
ART_STANDARD = (
    "选非露骨的二次元插画、成人 Cosplay 和公开成人写真。按主体表现、造型、构图、光影和画质评分，无需笑点。"
    "排除生活随拍、私人影像、年龄或公开属性存疑的敏感照片、聊天截图和表情包。"
)
ILLUSTRATION_STANDARD = "只选非露骨的二次元插画，按画面质量、构图和创意评分，不要求有笑点。排除真人照片、露骨内容、聊天截图和表情包。"
ILLUSTRATION_DEFAULTS = frozenset(
    (
        "",
        ILLUSTRATION_STANDARD,
        "只选二次元插画，按画面质量、构图和创意评分，不要求有笑点。排除聊天截图和表情包。",
    )
)
ART_GUIDE = (
    "只看作品本身，区分角色扮演、公开发行的人像摄影与生活随拍。成人角色扮演归成人Cosplay，"
    "成年模特公开创作的写真归公开成人写真，二次元绘画归二次元插画。不要因为是真人、单图、动图、无对话或无笑点而扣分。"
    "排除聊天截图、私照、偷拍、露骨内容和未成年或年龄存疑人物的性化描绘。不得仅凭衣着、体态、转发或标签推断成年和公开授权。"
    "年龄或是否为公开作品不明确的写真归写真待核，不能推荐。"
)

# Physical shape of a QQ forward. Be conservative about free-form captions:
# a normal conversation with an embedded picture must not become an album.
_CREDIT = re.compile(
    r"(?:标题|作品名?|画集名|写真集|图集|作者|画师|摄影(?:师)?|出镜|模特|署名|coser|by|photo(?:grapher)?|artist)"
    r"(?:\s*[:：]\s*|\s+)[\w \-·.《》「」【】]{1,42}|《[^《》\n]{1,40}》|"
    r"[\w ·-]{1,30}(?:写真集|图集|写真套图|组图)|©\s*[\w ·.-]{1,30}",
    re.I,
)
_CHAT_OR_LINK = re.compile(
    r"[\[\]@/\\?！!？]|https?:|www\.|\d{5,}|(?:回复|转发给|点击|关注|加群|私信|链接)", re.I
)


def is_art_album(item: dict) -> bool:
    if (
        item.get("kind") != "forward"
        or not eligible(item)
        or item.get("context_required")
        or item.get("archived")
    ):
        return False
    nodes = item["nodes"]
    if sum(len(node["images"]) for node in nodes) < 2:
        return False
    captions = 0
    for node in nodes:
        for line in node["text"].splitlines():
            text = unicodedata.normalize("NFKC", line).strip()
            if not text:
                continue
            captions += 1
            if captions > 3 or len(text) > 50 or _CHAT_OR_LINK.search(text) or not _CREDIT.fullmatch(text):
                return False
    return True


def accepts_art_item(rule: dict, item: dict) -> bool:
    if item.get("context_required") or item.get("archived") or not eligible(item):
        return False
    if item["kind"] == "image":
        return True
    return bool(
        rule.get("art_portraits") is True
        and rule.get("art_albums") is True
        and "forward" in rule.get("kinds", ())
        and is_art_album(item)
    )


def model_lane(rule: dict) -> str:
    lane = rule.get("lane", "fun")
    return "art_extended" if lane == "art" and rule.get("art_portraits") is True else lane


_PHOTO_HINT = re.compile(r"写真|cosplay|coser|角色扮演|造型摄影|主题棚拍|人像摄影", re.I)
_UNSUITABLE = re.compile(
    r"聊天截图|聊天记录|生活随拍|生活照|自拍日常|表情包|新闻截图|拍摄花絮|不是写真|并非写真"
)


def intake_subject(category: str, subject: str | None, description: str, tags: list[str]) -> str:
    """Resolve conflicting model fields without treating an aesthetic score as a category."""
    if subject is not None and subject not in ART_SUBJECTS:
        raise ValueError("invalid art subject")
    if category not in (
        "普通照片",
        "普通日常",
        "艺术创作",
        "无法分类",
        *PORTRAIT_CATEGORIES,
        PENDING_PORTRAIT,
    ):
        return category
    if _UNSUITABLE.search(description):
        return "普通照片" if category in (*PORTRAIT_CATEGORIES, PENDING_PORTRAIT, "艺术创作") else category
    if subject == "二次元插画" and category in ("普通日常", "艺术创作", "无法分类"):
        return subject
    if subject in (*PORTRAIT_CATEGORIES, PENDING_PORTRAIT):
        return subject
    if category in PORTRAIT_CATEGORIES and subject == "其他":
        return PENDING_PORTRAIT
    if category in ("普通照片", "普通日常", "艺术创作", "无法分类") and (
        _PHOTO_HINT.search(description) or any(_PHOTO_HINT.search(tag) for tag in tags)
    ):
        return PENDING_PORTRAIT
    return category
