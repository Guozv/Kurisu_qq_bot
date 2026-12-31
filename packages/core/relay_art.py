"""Visual subjects and structure checks for the opt-in portrait lane.

An intake hint can request a second look. It never authorizes a delivery.
No raw message text is used to infer someone's age or permission to share.
"""

from __future__ import annotations

from .relay_topics import eligible

PORTRAIT_CATEGORIES = ("成人Cosplay", "公开成人写真")
PENDING_PORTRAIT = "写真待核"
ART_SUBJECTS = ("二次元插画", *PORTRAIT_CATEGORIES, PENDING_PORTRAIT, "其他")
PREVIOUS_ART_STANDARD = (
    "选非露骨的二次元插画、成人 Cosplay 和公开成人写真。按主体表现、造型、构图、光影和画质评分，无需笑点。"
    "排除生活随拍、私人影像、年龄或公开属性存疑的敏感照片、聊天截图和表情包。"
)
ART_STANDARD = (
    "按主要分享目的识别涩图。二次元插画、成人 Cosplay 和公开成人写真以欣赏画面为主即可，"
    "不要求笑点、专业构图或出处证明。排除普通随拍、表情和聊天截图。"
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
    "涩图（art）看分享目的。主要想让人欣赏人物、妆造或画面，二次元插画、成人 Cosplay、公开成人写真都算。"
    "角色扮演、服装展示、人物摆拍和图集不要求笑点、专业构图或影棚画质。画质影响评分，不改变类别。"
    "普通生活随拍、无关壁纸、回话表情不算。聊天截图看对话，作品截图看作品，不要把配字、水印、手机状态栏当作主体。"
)
REVIEW_GUIDE = (
    "只做选材，不判断 QQ 是否违规。普通作品不要求商业证明、署名、出处或年龄证明。"
    "缺少这些信息本身不构成年龄或公开属性疑点，不因此扣分、待核或跳过。"
    "只有看不清用途或有具体可见疑点才待核，说明可见依据。"
    "明确偷拍、私密泄露、露骨内容、未成年性化描绘及可识别个人的证件或处分信息跳过。"
)


def art_intake_only(rule: dict | None) -> bool:
    """Only an explicitly opted-in art rule can use the live intake as its decision."""
    return bool(rule and rule.get("lane") == "art" and rule.get("art_intake_only") is True
                and rule.get("outbound_model") != "manual")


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
