"""One-off private relay ratings. No outbound message tools and no delivery state."""

import json
import time

from .hybrid import LocalCall
from .relay_ai import _CLASSIFICATION, _prepare, _privacy, _rating, _rating_fields, _safe, _unique
from .relay_art import is_art_album
from .relay_v2 import ART, FUN, REACTION_CAP, REACTION_GUIDE, SHARE_CATEGORIES, SHARE_GUIDE, display_category

# Kept solely to validate old local responses. No tag vocabulary is sent to the model.

_REASONS = {
    **{category: (category,) for category in SHARE_CATEGORIES},
    "聊天截图": ("神回复", "对话反转", "文字双关"),
    "梗图": ("图文错位", "出乎意料", "荒诞对比", "动作反差", "冷幽默", "槽点偏弱"),
    "上下文截图": ("需要上下文", "缺少前因"),
    "艺术创作": ("涩图", "角色写真", "主题棚拍", "造型摄影"),
    "插画": ("画面精致", "构图出彩", "创意突出", "画面普通"),
    "反应表情": ("单纯反应", "仅表达态度", "循环表情"),
    "普通图片": ("普通照片", "普通截图", "无明显槽点", "无法辨认"),
    "合并转发": ("巧妙接梗", "剧情反转", "前后呼应", "平淡对话", "缺乏铺垫", "离谱现场", "围观吃瓜", "抽象吐槽"),
}
_KIND = {reason: category for category, reasons in _REASONS.items() for reason in reasons}

_PROMPT = (
    SHARE_GUIDE + REACTION_GUIDE + _CLASSIFICATION
    + "仅供主人私下审阅。逐项独立定类和评分，不要比较或强制选优。待核也照实评审美，表情包只给0到19分。"
    "forward 只是打包方式，有对话时按完整内容看，标题署名不算对话。"
    "仅返回一个 JSON 对象，键为每项 id 的字符串，值为该项的七个字段。"
)


def _tags(record):
    if record["kind"] == "forward":
        if any(node.get("images") for node in record["nodes"]):
            return (_REASONS["合并转发"] + _REASONS["艺术创作"]
                    + _REASONS["插画"] + _REASONS["普通图片"] + _REASONS["反应表情"])
        return _REASONS["合并转发"]
    if record.get("requires_context"):
        return _REASONS["上下文截图"]
    return tuple(tag for tag, kind in _KIND.items() if kind != "合并转发")


def _schema(categories):
    def obj(fields):
        return {
            "type": "object",
            "properties": fields,
            "required": list(fields),
            "additionalProperties": False,
        }

    schema = obj({k: obj(_rating_fields(v)) for k, v in categories.items()})
    return {"type": "json_schema", "json_schema": {"name": "relay_ratings", "strict": True, "schema": schema}}


def _legacy_rating(rating, tags):
    score, tag = rating["score"], rating["tag"]
    if type(score) is not int or not 0 <= score <= 100 or tag not in tags:
        raise ValueError()
    kind = _KIND[tag]
    category = display_category(kind)
    reaction = kind == "反应表情"
    if reaction:
        score = min(REACTION_CAP, score)
    # Older private photo tags never constituted confirmation of age or public release.
    portrait = kind == "艺术创作"
    status = "pending" if portrait else ("" if category else "skipped")
    return dict(score=score, category=category, reason=tag, review_status=status, is_portrait=portrait,
                context_required=kind == "上下文截图", is_reaction=reaction)


def _decode(raw, keys, tags, counts, *, categories=None, context=(), sanitize=None):
    if not isinstance(raw, str) or len(raw) > 4096:
        raise ValueError()
    data = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(data, dict) or data.keys() != keys.keys():
        raise ValueError()
    result = {}
    now = time.time()
    for ordinal, key in keys.items():
        rating = data[ordinal]
        if isinstance(rating, dict) and set(rating) == {"score", "tag"}:
            fields = _legacy_rating(rating, tags[ordinal])
        else:
            fields = _rating(rating, sanitize=sanitize)
        if fields["category"] and categories and fields["category"] not in categories[ordinal]:
            raise ValueError()
        if not fields["review_status"]:
            fields["context_required"] |= ordinal in context
        result[key] = dict(status="scored", views=counts[ordinal], at=now, **fields)
    return result


def review_request(app, cache, rows, *, image_ocr=True):
    """Callers verify authorization before projecting and again before the request and each save."""
    if (
        not 1 <= len(rows) <= 4
        or len({row["gid"] for row in rows}) != 1
        or len({row["id"] for row in rows}) != len(rows)
    ):
        raise ValueError()
    rejected = {}
    original, messages, index = _prepare(
        app, cache, int(rows[0]["gid"]), rows, "", True, "fun", rejected=rejected, image_ocr=image_ocr
    )
    if not index:
        return None, [], None, {}, rejected
    records = [dict(record) for (record,) in original.payload["groups"]]
    keys = {str(i): value[0] for i, value in index.items()}
    rows_by_key = {row["id"]: row for row in rows}
    tags = {str(r["id"]): _tags(r) for r in records}
    counts = {str(r["id"]): sum(len(n.get("images", [])) for n in r["nodes"]) for r in records}
    context = {str(r["id"]) for r in records if r.get("requires_context")}
    categories = {}
    for record in records:
        ordinal = str(record["id"])
        row = rows_by_key[keys[ordinal]]
        art = counts[ordinal] and ordinal not in context and (row["kind"] == "image" or is_art_album(row))
        record["allowed_categories"] = categories[ordinal] = (FUN, ART) if art else (FUN,)
    privacy = _privacy(app, int(rows[0]["gid"]), rows)
    call = LocalCall(
        _PROMPT, dict(items=records), 128 * len(keys),
        lambda raw: _decode(raw, keys, tags, counts, categories=categories, context=context,
                            sanitize=lambda text: _safe(text, app.settings, privacy)),
        temperature=0,
    )
    output = call.messages()
    if isinstance(messages[1]["content"], list):
        parts = [{"type": "text", "text": output[1]["content"]}]
        for number, image in enumerate(messages[1]["content"][1:], 1):
            parts.extend([{"type": "text", "text": f"图{number}"}, image])
        output[1]["content"] = parts
    return call, output, _schema(categories), keys, rejected
