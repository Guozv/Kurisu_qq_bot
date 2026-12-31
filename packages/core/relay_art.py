"""Visual subjects and structure checks for the opt-in portrait lane.

An intake hint can request a second look. It never authorizes a delivery.
No raw message text is used to infer someone's age or permission to share.
"""

from __future__ import annotations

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
    "涩图（art）按欣赏画面的目的收非露骨二次元插画、成人Cosplay和公开成人写真。按造型、构图、光影和画质评分，"
    "无需笑点。公开创作不要求商业发行，手机状态栏本身不足以认定为生活照。"
    "排除偷拍、私照、露骨内容以及未成年或年龄存疑人物的性化描绘。"
    "真人写真与角色扮演需标明是真人，不能仅凭衣着、体态、标签或群聊转发推断成年或授权；年龄或公开性不明确时待核、不推荐。"
)


def is_art_album(item: dict) -> bool:
    """A complete picture-bearing forward is eligible for visual review.

    Only the model decides whether the pictures or the conversation are the
    point. The original nodes remain available for review and local filters.
    """
    return bool(
        item.get("kind") == "forward"
        and eligible(item)
        and not item.get("context_required")
        and not item.get("archived")
        and any(node["images"] for node in item["nodes"])
    )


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


def intake_subject(category: str, subject: str | None, description: str, tags: list[str]) -> str:
    """Read legacy structured subject fields. Free text and tags never decide the category."""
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
    if subject == "二次元插画" and category in ("普通日常", "艺术创作", "无法分类"):
        return subject
    if subject in (*PORTRAIT_CATEGORIES, PENDING_PORTRAIT):
        return subject
    if category in PORTRAIT_CATEGORIES and subject == "其他":
        return PENDING_PORTRAIT
    return category
