"""Owner-scoped switches. Proxy credentials never enter the state or the UI."""

from __future__ import annotations

from packages.core.personal_delivery import state, put
from packages.core.private_hybrid import configured, private_scope
from packages.core.profile_memory import ProfileError

NS = "private_reliability"
DEFAULTS = dict(connection=True, continuation=True, recovery=True, backup=False)


def policy(c, s):
    if not configured(s):
        return {k: False for k in DEFAULTS} | {"revision": 0}
    return {**DEFAULTS, "revision": 0, **state(c, NS, private_scope(s), {})}


def proxy(s, prefs):
    from urllib.parse import urlsplit

    value = getattr(s, "private_gpt_proxy", None)
    if not value or not prefs["connection"] or not prefs["backup"]:
        return None
    try:
        raw = value.get_secret_value().strip()
        url = urlsplit(raw)
        if (
            url.scheme in {"http", "https"}
            and url.hostname
            and url.port
            and not (url.query or url.fragment or url.path.strip("/"))
        ):
            return raw
    except (AttributeError, ValueError):
        pass
    return None


def change(c, s, key, value, revision):
    if not configured(s) or not isinstance(key, str) or key not in DEFAULTS or type(value) is not bool:
        raise ProfileError("无效的私人任务设置。")
    cfg = policy(c, s)
    if type(revision) is not int or cfg["revision"] != revision:
        raise ProfileError("设置已变化，请刷新。", 409)
    if key == "backup" and value and not proxy(s, {**cfg, "backup": True}):
        raise ProfileError("请先开启连接保护，并在服务端配置可信的备用代理。")
    if key == "continuation" and not value:
        from packages.core.file_continuation import clear

        clear(c, s)
        cfg["invalidated"] = cfg.get("invalidated", 0) + 1
    if key == "connection" and not value:
        cfg["backup"] = False
    put(c, NS, private_scope(s), {**cfg, key: value, "revision": revision + 1})
