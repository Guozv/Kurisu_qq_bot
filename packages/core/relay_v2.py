"""Two sharing lanes, legacy projections and scoring contracts for Relay."""

from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timedelta, timezone

from .relay_art import PENDING_PORTRAIT, PORTRAIT_CATEGORIES, accepts_art_item, art_intake_only, intake_subject

BJ = timezone(timedelta(hours=8))
PROMPT_VERSION = "relay-v2.8"
# Previously rejected captures can receive a score, never a new automatic delivery.
LIVE_SCORING_VERSION = 25
LEGACY_PROMPT_VERSIONS = (
    "relay-v2.0", "relay-v2.1", "relay-v2.2", "relay-v2.3", "relay-v2.4", "relay-v2.5", "relay-v2.6", "relay-v2.7",
)
FUN, ART = "屎", "涩图"
LANE_CATEGORY = {"fun": FUN, "art": ART}
ALL_CATEGORIES = (FUN, ART)
CATEGORY_TREE = {cat: (cat,) for cat in ALL_CATEGORIES}
REVIEW_STATUSES = ("", "pending", "skipped")

# Only legacy records and older clients need these names. Never ask a model to
# choose among them, or use them as destinations.
SHARE_CATEGORIES = ("抽象发言", "离谱发言", "逆天发言", "尴尬名场面", "奇葩新闻", "吃瓜材料", "荒诞事件", "怪图")
SHARE_GUIDE = (
    "屎（fun）有槽点就搬，不要求笑点或完整故事。先想朋友收到后能聊哪件具体的事。"
    "荒诞操作、尴尬名场面和奇葩新闻都可分享。重视人说的话和实际诉求之间的反差，"
    "例如打感情牌却另有所求。也重视具体规则和实际利益冲突，如看似正常的安排却让人吃亏。"
    "有这种具体细节，严肃或只有一句也能有很强分享欲。"
    "公告、通知或聊天里一句出乎意料的要求、措辞或后果本身就可能是梗，不必等人接话。"
    "仅靠名气、文字排得怪、拟人摆拍、热搜标题、事故严重程度或围观个人遭遇，缺乏独立看点就跳过。"
    "结合上下文完整性和主人偏好，不固定加权。"
)
FUN_STANDARD = (
    "有槽点就搬，不要求笑点。看完想发给群友吐槽的发言、截图、梗图、漫画、新闻、动图或图文打包都可以。"
    "结合具体槽点、分享欲、上下文完整性和主人偏好独立评分。纯反应表情不转发，有独立梗或槽点的表情可选。"
    "只有理解内容确实需要缺失的讨论时才补上下文。"
)
_LEGACY_FUN_STANDARD = (
    "有槽点就搬，不要求笑点。抽象、离谱、逆天发言、尴尬名场面、奇葩新闻、吃瓜材料、荒诞事件、怪图都算。"
    "留意打包记录、聊天截图、抽象帖子配神评、搞笑新闻、长图、漫画、整活拼图和动图。"
    "综合看抽象程度、槽点、分享欲、上下文完整性和主人偏好。通知、判决书等文书和额度提醒截图必须匹配匿名关联讨论。"
    "排除普通日常、反应表情、普通照片和纯壁纸。"
)
LEGACY_FUN_STANDARDS = frozenset((
    _LEGACY_FUN_STANDARD,
    FUN_STANDARD.replace("纯反应表情不转发，有独立梗或槽点的表情可选", "纯反应表情只归档，有独立梗或槽点的表情可选"),
    "只选笑点完整、离开原群也能看懂的内容。优先选有反转的聊天记录或聊天截图、抽象帖子配神评、搞笑新闻、长图、漫画和整活拼图。判决书、额度提醒等截图必须附上匿名关联讨论。排除反应表情、普通照片和壁纸。",
    "只选笑点完整、离开原群也能看懂的内容。留意打包记录里的妙答、聊天截图、抽象帖子配神评、抽象梗图、搞笑新闻、长图、漫画和整活拼图。一句双关、图文错位或动图里的动作反差也能构成笑点。判决书、额度提醒等截图必须附上匿名关联讨论。排除反应表情、普通照片和壁纸。",
))
REACTION_CATEGORIES = frozenset({"反应表情", "单纯情绪表达", "反应动图"})
REACTION_GUIDE = (
    "看整件用途。若只是替人回一句话，填 is_reaction=true、review_status=skipped。"
    "动漫表情、人物神态加万能语录的反应图、庆祝发财或数字接梗的情绪循环，常是通用反应模板。"
    "多句互不相关的表情语录拼在一起仍是表情合集。GIF 切帧不算多格剧情，画工好也不等于独立插画。"
    "聊天记录按上下句连读，能说清当事人的具体诉求或反常动机就是独立事件，填 false。"
    "具体矛盾、前后呼应的梗也可选，别把含有头像或表情的对话当表情包。"
    "内容普通或分享欲低不等于纯反应表情。待核、跳过也照实给分。"
)
CONTEXT_GUIDE = (
    "requires_context=true 才是已确认必须补充匿名关联讨论。reply_hint 和 context_hint 只是线索。"
    "图内能读出做法和影响就自足。核实真伪或了解更多背景不算缺上下文。"
    "通知、文书、额度提醒等若缺了讨论才无法看懂，说明缺失之处，不能编造。"
)


# Historical aliases are read-only. Retain their original semantics for in-flight work.
_LEGACY_TREE: dict[str, tuple[str, ...]] = {
    "聊天记录": ("合并转发", "聊天截图"),
    "好屎精选": SHARE_CATEGORIES,
    "搞笑图片": ("抽象梗图", "神评论", "搞笑新闻"),
    "叙事图片": ("长图", "漫画", "整活拼图"),
    "动态图片": ("动态梗图", "反应动图"),
    "上下文依赖": ("通知截图", "事件截图", "文书截图", "额度提醒"),
    "插画": ("二次元插画", "艺术创作"),
    "写真": (*PORTRAIT_CATEGORIES, PENDING_PORTRAIT),
    "普通内容": ("普通日常", "普通照片", "普通截图", "壁纸"),
    "表情": ("反应表情", "单纯情绪表达"),
    "其他": ("无法辨认", "无法分类"),
}

CATEGORY_TO_PRIMARY: dict[str, str] = {
    sub: primary for primary, subs in {**_LEGACY_TREE, **CATEGORY_TREE}.items() for sub in subs
}

# Compatibility mapping from V1 labels to V2 taxonomy.
LEGACY_CATEGORY_MAP: dict[str, str] = {
    "原生记录": "合并转发",
    "合并转发": "合并转发",
    "聊天截图": "聊天截图",
    "梗图": "抽象梗图",
    "抽象梗图": "抽象梗图",
    "帖子神评论": "神评论",
    "神评论": "神评论",
    "搞笑新闻": "搞笑新闻",
    "搞笑长图": "长图",
    "长图": "长图",
    "漫画": "漫画",
    "整活拼图": "整活拼图",
    "动态梗图": "动态梗图",
    "反应动图": "反应动图",
    "上下文截图": "事件截图",
    "通知截图": "通知截图",
    "事件截图": "事件截图",
    "文书截图": "文书截图",
    "插画": "二次元插画",
    "二次元插画": "二次元插画",
    "艺术创作": "艺术创作",
    "普通图片": "普通截图",
    "普通照片": "普通照片",
    "普通截图": "普通截图",
    "壁纸": "壁纸",
    "反应表情": "反应表情",
    "单纯情绪表达": "单纯情绪表达",
    "未评分": "无法分类",
}

INTAKE_MODELS = ("qwen", "gpt", "paused")
OUTBOUND_MODELS = ("gpt", "qwen", "local", "manual")
REASONING_EFFORTS = ("low", "medium", "high")
FEEDBACK_SIGNALS = (
    "like",
    "dislike",
    "top_tier",
    "not_funny",
    "wrong_category",
    "needs_context",
    "manual_score",
    "exclude",
)

# Persistent evaluation job statuses (Part C 5.3).
JOB_STATUSES = (
    "collected",
    "pending_intake",
    "intake_done",
    "pending_context",
    "pending_outbound",
    "outbound_done",
    "pending_delivery",
    "sent",
    "intake_below",
    "category_mismatch",
    "review_pending",
    "skipped",
    "archived",
    "missing_context",
    "outbound_below",
    "duplicate",
    "waiting_quota",
    "waiting_intake_quota",
    "waiting_outbound_quota",
    "waiting_delivery_quota",
    "waiting_vision",
    "model_unavailable",
    "excluded",
    "revoked",
    "expired",
    "in_outbox",
    "sending",
    "partial_sent",
    "delivery_failed",
    "delivery_uncertain",
    "review_only",
    "waiting_manual",
    "cancelled",
)

OFFLINE_BACKOFF: tuple[int, ...] = (15, 30, 60, 120, 300)
QWEN_RETRY_BACKOFF = (60, 300, 900, 1800, 3600)
PRIORITY_MANUAL = 0
PRIORITY_LIVE = 1
PRIORITY_RETRY = 2
PRIORITY_HISTORY = 3

# Centralized lifecycle status sets (P1-3): reused across cancellation, revocation & UI.
QUOTA_WAIT_STATUSES = (
    "waiting_quota",
    "waiting_intake_quota",
    "waiting_outbound_quota",
    "waiting_delivery_quota",
)
CANCELLABLE_JOB_STATUSES = (
    "model_unavailable",
    "pending_intake",
    "pending_context",
    "pending_outbound",
    "pending_delivery",
    *QUOTA_WAIT_STATUSES,
    "waiting_vision",
    "waiting_manual",
)
CANCELLABLE_CANDIDATE_STATUSES = (
    "model_unavailable",
    "pending_context",
    "pending_outbound",
    "pending_delivery",
    *QUOTA_WAIT_STATUSES,
    "waiting_vision",
    "waiting_manual",
)
TERMINAL_DELIVERY_STATUSES = frozenset(("sent", "delivery_uncertain"))
# Manual/consent stop states that MUST NOT be overwritten by Outbox receipt sync.
STOPPED_CANDIDATE_STATUSES = frozenset(("cancelled", "excluded", "revoked"))

ASSESSMENT_STATUSES = (
    "completed",
    "failed",
    "unavailable",
    "invalid_output",
    "excluded",
    "legacy",
)

FUN_PRIMARIES = frozenset((FUN, "好屎精选", "聊天记录", "搞笑图片", "叙事图片", "动态图片"))
ART_PRIMARIES = frozenset((ART, "插画", "写真"))
CONTEXT_PRIMARIES = frozenset(("上下文依赖",))

DEFAULT_INTAKE_THRESHOLDS = {FUN: 50, ART: 50}
DEFAULT_OUTBOUND_THRESHOLDS = {FUN: 75, ART: 70}


def display_category(category: str) -> str:
    """Fold an old label to a single destination, without modifying the source row."""
    category = LEGACY_CATEGORY_MAP.get(category, category)
    if not category or category in REACTION_CATEGORIES:
        return ""
    primary = CATEGORY_TO_PRIMARY.get(category, category)
    if primary in FUN_PRIMARIES or primary in CONTEXT_PRIMARIES:
        return FUN
    if primary in ART_PRIMARIES:
        return ART
    return ""


def review_status_for(assessment: dict | None) -> str:
    if not assessment or assessment.get("status", "completed") not in ("completed", "legacy", "scored"):
        return ""
    state = assessment.get("review_status", "")
    if state:
        return state if state in REVIEW_STATUSES else "pending"
    category = assessment.get("category")
    if category == PENDING_PORTRAIT or (
        category == "艺术创作" and (assessment.get("stage") == "legacy" or assessment.get("status") == "scored")
    ):
        # In V1 this label included photos, without a public/adult check.
        return "pending"
    if assessment.get("is_reaction") or (category and not display_category(category)):
        return "skipped"
    return ""


def is_portrait(assessment: dict) -> bool:
    return bool(assessment.get("is_portrait") or assessment.get("category") in (*PORTRAIT_CATEGORIES, PENDING_PORTRAIT))


def assessment_matches(assessment: dict, rule: dict, *, context_required: bool = False) -> bool:
    """All delivery paths must honor a hold even when the aesthetic score is high."""
    if review_status_for(assessment) or assessment.get("is_reaction"):
        return False
    lane = rule.get("lane", "fun")
    if is_portrait(assessment) and (lane != "art" or rule.get("art_portraits") is not True):
        return False
    return category_matches_lane(
        LEGACY_CATEGORY_MAP.get(assessment.get("category", ""), assessment.get("category", "")),
        lane, context_required=context_required, rule=rule,
    )


def default_v2_config() -> dict:
    return {
        "enabled": False,  # Safe rollout Phase 1: compat mode until owner enables V2.
        "enabled_at": 0.0,  # Persisted once on first enable to block old-material backfill.
        "intake_model": "qwen",
        "source_intake_models": {},
        "default_outbound_model": "gpt",
        "intake_batch_size": 4,
        "intake_preview_limit": 5,
        "intake_coalesce_seconds": 2,
        "qwen_timeout": 90,
        "qwen_max_output_tokens": 2048,
        "idle_poll_seconds": 15,
        "outbound_batch_size": 4,
        "outbound_preview_limit": 5,
        "gpt_reasoning_effort": "medium",
        "gpt_timeout": 90,
        "gpt_concurrency": 1,
        "gpt_daily_limit": 30,
        "gpt_hourly_limit": 6,
        "independent_review": True,
        "use_preferences": True,
        "auto_fallback": False,
        "max_auto_age_hours": 6,
        "max_retries": 3,
        "retry_backoff": [60, 300, 900],
        "intake_thresholds": dict(DEFAULT_INTAKE_THRESHOLDS),
        "outbound_thresholds": dict(DEFAULT_OUTBOUND_THRESHOLDS),
        "prompt_version": PROMPT_VERSION,
        "config_version": 1,
        "intake_config_version": 1,
        "outbound_config_version": 1,
        "preference_version": 0,
        "paused": False,
        "intake_paused": False,
        "outbound_paused": False,
        "history_paused": False,
    }


def normalize_v2_config(raw: dict | None) -> dict:
    base = default_v2_config()
    if not isinstance(raw, dict):
        return base
    for key in (
        "enabled",
        "use_preferences",
        "auto_fallback",
        "paused",
        "intake_paused",
        "outbound_paused",
        "history_paused",
    ):
        if type(raw.get(key)) is bool:
            base[key] = raw[key]
    if raw.get("intake_model") in INTAKE_MODELS:
        base["intake_model"] = raw["intake_model"]
    if type(raw.get("enabled_at")) in (int, float) and math.isfinite(raw["enabled_at"]) and raw["enabled_at"] >= 0:
        base["enabled_at"] = float(raw["enabled_at"])
    if raw.get("default_outbound_model") in OUTBOUND_MODELS:
        base["default_outbound_model"] = raw["default_outbound_model"]
    if raw.get("gpt_reasoning_effort") in REASONING_EFFORTS:
        base["gpt_reasoning_effort"] = raw["gpt_reasoning_effort"]
    if isinstance(raw.get("source_intake_models"), dict):
        base["source_intake_models"] = {
            str(k): v for k, v in raw["source_intake_models"].items() if v in INTAKE_MODELS
        }
    for key, low, high in (
        ("intake_batch_size", 1, 4),
        ("intake_preview_limit", 1, 5),
        ("intake_coalesce_seconds", 0, 10),
        ("qwen_timeout", 15, 180),
        ("qwen_max_output_tokens", 256, 4096),
        ("idle_poll_seconds", 5, 60),
        ("outbound_batch_size", 1, 4),
        ("outbound_preview_limit", 1, 5),
        ("gpt_timeout", 15, 180),
        ("gpt_concurrency", 1, 1),
        ("gpt_daily_limit", 0, 1000),
        ("gpt_hourly_limit", 0, 100),
        ("max_auto_age_hours", 1, 72),
        ("max_retries", 0, 6),
        ("config_version", 1, 10**9),
        ("intake_config_version", 1, 10**9),
        ("outbound_config_version", 1, 10**9),
        ("preference_version", 0, 10**9),
    ):
        val = raw.get(key)
        if type(val) is int and low <= val <= high:
            base[key] = val
    for map_key, defaults in (
        ("intake_thresholds", DEFAULT_INTAKE_THRESHOLDS),
        ("outbound_thresholds", DEFAULT_OUTBOUND_THRESHOLDS),
    ):
        incoming = raw.get(map_key)
        if isinstance(incoming, dict):
            for k in defaults:
                # Keep an existing installation's lane defaults. Individual rules
                # always take precedence, including an explicit zero intake gate.
                v = incoming.get(k, incoming.get("插画" if k == ART else "好屎精选"))
                if type(v) is int and 0 <= v <= 100:
                    base[map_key][k] = v
    if isinstance(raw.get("retry_backoff"), list) and all(
        type(x) is int and 1 <= x <= 86400 for x in raw["retry_backoff"]
    ):
        if raw["retry_backoff"]:
            base["retry_backoff"] = list(raw["retry_backoff"][:6])
    if (isinstance(raw.get("prompt_version"), str) and 1 <= len(raw["prompt_version"]) <= 32
            and raw["prompt_version"] not in LEGACY_PROMPT_VERSIONS):
        base["prompt_version"] = raw["prompt_version"]
    return base


def effective_intake_model(v2: dict, gid: str) -> str:
    if v2.get("paused"):
        return "paused"
    return v2.get("source_intake_models", {}).get(str(gid), v2.get("intake_model", "qwen"))


def effective_outbound_model(rule: dict, v2: dict) -> str:
    if art_intake_only(rule):
        return "local"
    chosen = rule.get("outbound_model")
    if chosen in OUTBOUND_MODELS:
        return chosen
    if rule.get("model") in ("qwen", "gpt"):
        return rule["model"]
    return v2.get("default_outbound_model", "gpt")


def intake_threshold_for(category: str, lane: str, v2: dict, rule: dict | None = None) -> int:
    if rule and type(rule.get("intake_threshold")) is int and 0 <= rule["intake_threshold"] <= 100:
        return rule["intake_threshold"]
    thresholds = v2.get("intake_thresholds", DEFAULT_INTAKE_THRESHOLDS)
    label = LANE_CATEGORY[lane]
    return thresholds.get(label, thresholds.get("插画" if lane == "art" else "好屎精选", 50))


def outbound_threshold_for(category: str, lane: str, v2: dict, rule: dict | None = None) -> int:
    if rule and type(rule.get("threshold")) is int and 1 <= rule["threshold"] <= 100:
        return rule["threshold"]
    thresholds = v2.get("outbound_thresholds", DEFAULT_OUTBOUND_THRESHOLDS)
    label = LANE_CATEGORY[lane]
    return thresholds.get(label, thresholds.get("插画" if lane == "art" else "好屎精选", 70 if lane == "art" else 75))


def category_matches_lane(
    category: str, lane: str, *, context_required: bool = False, rule: dict | None = None, intake: bool = False,
) -> bool:
    if category in REACTION_CATEGORIES or (context_required and lane != "fun"):
        return False
    primary = CATEGORY_TO_PRIMARY.get(category)
    if not primary:
        return False
    if lane == "art":
        if primary == "写真":
            return bool(rule and rule.get("art_portraits") is True and category != PENDING_PORTRAIT)
        return primary in ART_PRIMARIES
    if lane == "fun":
        return primary in FUN_PRIMARIES or (context_required and primary in CONTEXT_PRIMARIES)
    return False


def primary_score_for(assessment: dict, lane: str) -> int | None:
    value = assessment.get("art_score" if lane == "art" else "share_score")
    if value is None and lane == "fun":
        value = assessment.get("humor_score")
    if type(value) is int and 0 <= value <= 100:
        return value
    score = assessment.get("score")
    if type(score) is int and 0 <= score <= 100:
        return score
    return None


def confirmed_art_intake(item: dict, intake: dict | None, rule: dict, v2: dict) -> bool:
    """Verify the current item's live visual decision, including a reused rating's own record."""
    if not art_intake_only(rule) or not intake or not accepts_art_item(rule, item):
        return False
    if (item.get("historical") or item.get("legacy_material") or item.get("excluded")
            or min(item.get("at", 0), item.get("first_seen", 0)) <= rule.get("since", 0)
            or intake.get("status") != "completed" or intake.get("origin") != "live"
            or intake.get("stage") != "intake" or intake.get("rule_id") != ""
            or intake.get("item_id") != item["id"] or intake.get("gid") != item["gid"]
            or intake.get("prompt_version") != v2.get("prompt_version", PROMPT_VERSION)
            or intake.get("model") not in ("qwen", "gpt", "qoder_cn") or intake.get("category") != ART
            or not intake.get("views") or not any(n["images"] for n in item["nodes"])
            or not assessment_matches(intake, rule, context_required=bool(intake.get("context_required")))
            or intake.get("reaction_check") in ("disputed", "unavailable", "confirmed")):
        return False
    # Pure Qwen images must have actually passed the before-storage check.
    gate = item.get("purpose_gate")
    if intake["model"] in ("qwen", "qoder_cn") and not any(n["text"].strip() for n in item["nodes"]):
        return gate == "standalone"
    return gate in (None, "standalone")


def art_approval_matches(candidate, item, intake, rule, v2):
    """Both queue references must point at this exact, still-current intake."""
    return bool(candidate and intake and intake.get("id")
                and candidate["intake_assessment_id"] == candidate["outbound_assessment_id"] == intake["id"]
                and confirmed_art_intake(item, intake, rule, v2))


def bj_day_and_hour(now: float) -> tuple[str, str]:
    dt = datetime.fromtimestamp(now, BJ)
    return dt.strftime("%Y-%m-%d"), dt.strftime("%Y-%m-%dT%H")


def next_bj_midnight(now: float) -> float:
    dt = datetime.fromtimestamp(now, BJ)
    nxt = (dt + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return nxt.timestamp()


def next_bj_hour(now: float) -> float:
    dt = datetime.fromtimestamp(now, BJ)
    nxt = (dt + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
    return nxt.timestamp()


class AssessmentJSONError(ValueError):
    """Invalid JSON, with no provider content in the error message."""

    error_code = "invalid_json"


class AssessmentFieldError(ValueError):
    """Only code-defined names may enter diagnostics, never model values or keys."""

    error_code = "invalid_fields"

    def __init__(self, field: str):
        self.field = field
        super().__init__(f"字段无效：{field}")


def _strict_score(value, name: str) -> int:
    if type(value) is float and value.is_integer():
        value = int(value)
    if type(value) is not int or not 0 <= value <= 100:
        raise AssessmentFieldError(name)
    return value


def _strict_confidence(value) -> float:
    if type(value) not in (int, float) or not 0 <= value <= 1:
        raise AssessmentFieldError("confidence")
    return round(float(value), 4)


def _short_text(value, max_len: int, name: str) -> str:
    if not isinstance(value, str):
        raise AssessmentFieldError(name)
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise AssessmentFieldError(name) from None
    return value.strip()[:max_len]


def _review_fields(raw: dict) -> tuple[str, str, bool, bool]:
    category = raw.get("category")
    if not isinstance(category, str):
        raise AssessmentFieldError("category")
    if category in ALL_CATEGORIES or not category:
        state = raw.get("review_status")
        if state not in REVIEW_STATUSES:
            raise AssessmentFieldError("review_status")
        for key in ("is_portrait", "is_reaction"):
            if type(raw.get(key)) is not bool:
                raise AssessmentFieldError(key)
        if not category and not state and not raw["is_reaction"]:
            raise AssessmentFieldError("category")
        return category, state, raw["is_portrait"], raw["is_reaction"]
    # Compatibility for already decoded legacy assessments. New prompt decoders
    # only admit the two current labels and never accept a category from stage 2.
    if category not in CATEGORY_TO_PRIMARY or "review_status" in raw:
        raise AssessmentFieldError("category")
    return category, "", category in PORTRAIT_CATEGORIES, category in REACTION_CATEGORIES


def validate_intake_assessment(
    raw: dict,
    *,
    model: str,
    model_version: str = "configured-model",
    prompt_version: str = PROMPT_VERSION,
) -> dict:
    """Strictly validate a single Stage-1 intake model JSON object (Part A 3.2)."""
    if not isinstance(raw, dict):
        raise ValueError("intake item must be an object")
    if model not in ("qwen", "gpt", "qoder_cn", "manual"):
        raise ValueError("invalid model")
    category, review, portrait, reaction = _review_fields(raw)
    description = _short_text(raw.get("description", ""), 150, "description")
    share_score = _strict_score(raw.get("share_score", raw.get("humor_score")), "share_score")
    if "humor_score" in raw and _strict_score(raw["humor_score"], "humor_score") != share_score:
        raise AssessmentFieldError("share_score/humor_score")
    art_score = _strict_score(raw.get("art_score"), "art_score")
    quality_score = _strict_score(raw["quality_score"], "quality_score") if "quality_score" in raw else None
    context_required = raw.get("context_required")
    if type(context_required) is not bool:
        raise AssessmentFieldError("context_required")
    context_required |= CATEGORY_TO_PRIMARY.get(category) in CONTEXT_PRIMARIES
    context_reason = _short_text(raw.get("context_reason", ""), 100, "context_reason")
    tags = raw.get("tags", [])
    if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
        raise AssessmentFieldError("tags")
    clean_tags = [_short_text(tag, 24, "tags") for tag in tags if tag.strip()][:5]
    if "review_status" in raw:
        if reaction or review == "skipped":
            category, review = "", "skipped"
        elif (portrait and category != ART) or (category == ART and context_required):
            review = "pending"
        if review == "skipped":
            context_required, context_reason = False, ""
    elif model != "manual":
        category = intake_subject(category, raw.get("art_subject"), description, clean_tags)
        portrait = category in (*PORTRAIT_CATEGORIES, PENDING_PORTRAIT)
    if reaction:
        review, context_required, context_reason = "skipped", False, ""
    reason = _short_text(raw.get("reason", ""), 100, "reason")
    confidence = _strict_confidence(raw["confidence"]) if "confidence" in raw else None
    return {
        "stage": "intake",
        "model": model,
        "model_version": str(model_version or "configured-model")[:64],
        "prompt_version": str(prompt_version or PROMPT_VERSION)[:32],
        "category": category,
        "primary_category": CATEGORY_TO_PRIMARY.get(category, ""),
        "review_status": review,
        "is_portrait": portrait,
        "is_reaction": reaction,
        "description": description,
        "share_score": share_score,
        "humor_score": share_score,  # V2.1 readers
        "art_score": art_score,
        "quality_score": quality_score,
        "score": art_score if raw["category"] == ART or CATEGORY_TO_PRIMARY.get(category) in ART_PRIMARIES else share_score,
        "context_required": context_required,
        "context_reason": context_reason,
        "tags": clean_tags,
        "reason": reason,
        "confidence": confidence,
        "status": "completed",
    }


def validate_outbound_assessment(
    raw: dict,
    *,
    model: str,
    model_version: str = "configured-model",
    prompt_version: str = PROMPT_VERSION,
) -> dict:
    """Strictly validate a single Stage-2 outbound model JSON object (Part D 6.5)."""
    if not isinstance(raw, dict):
        raise ValueError("outbound item must be an object")
    if model not in ("qwen", "gpt", "qoder_cn", "local", "manual"):
        raise ValueError("invalid model")
    category, review, portrait, reaction = _review_fields(raw)
    score = _strict_score(raw.get("score"), "score")
    recommend = raw.get("recommend")
    if type(recommend) is not bool:
        raise AssessmentFieldError("recommend")
    reason = _short_text(raw.get("reason", ""), 100, "reason")
    confidence = _strict_confidence(raw["confidence"]) if "confidence" in raw else None
    if review or category == PENDING_PORTRAIT or not category:
        recommend = False
    if portrait and category == FUN and not review:
        review, recommend = "pending", False
    if reaction:
        review, recommend = "skipped", False
    return {
        "stage": "outbound",
        "model": model,
        "model_version": str(model_version or "configured-model")[:64],
        "prompt_version": str(prompt_version or PROMPT_VERSION)[:32],
        "category": category,
        "primary_category": CATEGORY_TO_PRIMARY.get(category, ""),
        "review_status": review,
        "is_portrait": portrait,
        "is_reaction": reaction,
        "score": score,
        "context_required": CATEGORY_TO_PRIMARY.get(category) in CONTEXT_PRIMARIES,
        "recommend": recommend,
        "reason": reason,
        "confidence": confidence,
        "status": "completed",
    }


def context_fingerprint(context: dict | None) -> str:
    if not context:
        return ""
    canonical = json.dumps(context, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]


def standard_version(lane: str, standard: str) -> str:
    payload = json.dumps({"lane": lane, "standard": (standard or "").strip()}, ensure_ascii=False)
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def build_cache_key(
    *,
    content_fp: str,
    model: str,
    stage: str,
    prompt_version: str = PROMPT_VERSION,
    rule_standard_ver: str = "",
    intake_positions=(),
    kind: str = "",
    context_required: bool = False,
    reply_hint: bool = False,
    preview_limit: int = 5,
    image_ocr: bool = True,
    context_fp: str = "",
    preference_version: int = 0,
    auth_scope: str = "",
    model_version: str = "",
) -> str:
    """Deterministic assessment cache key (Part E 7.5).

    Excludes threshold, hourly limit, targets, send hours, and delay so editing
    those local delivery settings never triggers redundant model calls.
    Includes auth_scope (bot:owner:gid) so different sources/owners never share
    private evaluations.
    """
    body = {
        "fp": content_fp,
        "m": model,
        "mv": model_version,
        "s": stage,
        "pv": prompt_version,
        "protocol": PROMPT_VERSION,
        "rv": rule_standard_ver,
        "pl": int(preview_limit),
        "ocr": bool(image_ocr),
        "cfp": context_fp,
        "pref": int(preference_version),
        "as": auth_scope,
    }
    if kind or context_required:
        body["kind"] = kind
        body["context_required"] = bool(context_required)
    if reply_hint:
        body["reply_hint"] = True
    if intake_positions:
        body["intake_positions"] = list(intake_positions)
    raw = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def can_reuse_intake_as_outbound(
    intake: dict | None,
    *,
    outbound_model: str,
    prompt_version: str,
    input_cache_key: str,
    intake_cache_key: str,
    context_fp: str = "",
) -> bool:
    """Part D 6.2: Reuse stage-1 result only when model, prompt, input and criteria match."""
    if not intake or intake.get("status") != "completed":
        return False
    if outbound_model == "local":
        return True
    if intake.get("model") != outbound_model:
        return False
    if intake.get("prompt_version") != prompt_version:
        return False
    if context_fp and not intake.get("context_fp"):
        return False
    return bool(input_cache_key and intake_cache_key and input_cache_key == intake_cache_key)
