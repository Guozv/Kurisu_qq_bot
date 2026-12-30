"""Owner-only execution and autonomous-mode grants."""

from __future__ import annotations

from contextlib import closing

from packages.core.personal_delivery import route, state
from packages.core.private_hybrid import configured, private_scope

NS = "personal_execution"
AUTONOMOUS_NS = "agent_autonomous"


def current(c, settings):
    return {"enabled": True, "revision": 0, **state(c, NS, private_scope(settings), {})}


def enabled(settings, db):
    return (
        configured(settings)
        and db.get_state("features", "personal_agent", True)
        and db.get_state(NS, private_scope(settings), {}).get("enabled", True) is True
    )


def autonomous_policy(c, settings):
    cfg = state(c, AUTONOMOUS_NS, private_scope(settings), {})
    return {"enabled": cfg.get("enabled") is True, "revision": cfg.get("revision", 0)}


def autonomous_revision(settings, db):
    """Capture the grant for one turn. Off/on cycles invalidate the old grant."""
    if not configured(settings):
        return None
    with closing(db.connect()) as c:
        c.execute("BEGIN")
        cfg = autonomous_policy(c, settings)
        if (
            cfg["enabled"]
            and route(c, settings)
            and state(c, "features", "personal_agent", True)
            and current(c, settings)["enabled"] is True
        ):
            return cfg["revision"]
    return None


def autonomous(settings, db):
    return autonomous_revision(settings, db) is not None
