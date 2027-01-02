"""Independent GPT budgets for direct conversation and proactive replies."""

from packages.core.profile_errors import ProfileError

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


# Legacy settings remain untouched. The serving process opts in once at startup;
# library callers using policy()/save() keep their original fixed behaviour.
NS = "gpt_tiering"
MODES = ("smart", "original", "fixed")
DEPTHS = ("low", "medium", "high", "xhigh", "max")
DEFAULTS = {
    "mode": "smart",
    "casual": "medium",
    "deep": "max",
    "automatic": "medium",
    "fixed": "high",
    "seconds": 300,
}


def check(key, value):
    if key == "seconds":
        return type(value) is int and 60 <= value <= 300
    if key == "mode":
        return value in MODES
    return key in DEFAULTS and value in DEPTHS


def key_for(bot, kind, target):
    return str(bot) if kind == "default" else f"{bot}:{kind}:{target}"


def enable_tiering(settings, db):
    from packages.core.reasoning_turn import SCHEMA

    db.execute_script(SCHEMA)
    with db.transaction() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO state VALUES(?,?,?)", (NS, str(settings.bot_qq), '{"mode":"smart"}')
        )


def tiering(settings, db, kind, target):
    bot = settings.bot_qq
    base = db.get_state(NS, str(bot), None)
    local = db.get_state(NS, key_for(bot, kind, target), {}) if kind != "default" else {}
    if base is None and not local:
        return {**DEFAULTS, "mode": "original", "seconds": min(300, policy(settings, db)["seconds"])}
    values = DEFAULTS.copy()
    for row in (base, local):
        if isinstance(row, dict):
            values.update({k: v for k, v in row.items() if check(k, v)})
    if values["mode"] == "original":
        values["seconds"] = min(300, policy(settings, db)["seconds"])
    return values
