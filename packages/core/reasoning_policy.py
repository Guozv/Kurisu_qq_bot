"""Independent GPT budgets for direct conversation and proactive replies."""

from packages.core.profile_memory import ProfileError

LEVELS = {"provider_default", "low", "medium", "high", "xhigh", "max"}


def policy(settings, db):
    return {
        "direct": settings.chatgpt_chat_reasoning_effort,
        "automatic": settings.chatgpt_chat_reasoning_effort,
        "seconds": 300,
        **db.get_state("gpt_reasoning", str(settings.bot_qq), {}),
    }


def save(settings, db, values):
    if not isinstance(values, dict) or set(values) != {"direct", "automatic", "seconds"}:
        raise ProfileError("推理设置字段无效。")
    if any(not isinstance(values[k], str) or values[k] not in LEVELS for k in ("direct", "automatic")):
        raise ProfileError("推理档位无效。")
    if type(values["seconds"]) is not int or not 60 <= values["seconds"] <= 600:
        raise ProfileError("等待上限应为 60–600 秒。")
    db.set_state("gpt_reasoning", str(settings.bot_qq), values)
    return values
