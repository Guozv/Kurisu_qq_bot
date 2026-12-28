"""Owner-only v4.3 strategy. Independent from group and provider switches."""

from __future__ import annotations

from packages.core.private_hybrid import configured, private_scope
from packages.core.personal_delivery import state

NS = "personal_execution"


def current(c, settings):
    return {"enabled": True, "revision": 0, **state(c, NS, private_scope(settings), {})}


def enabled(settings, db):
    return (
        configured(settings)
        and db.get_state("features", "personal_agent", True)
        and db.get_state(NS, private_scope(settings), {}).get("enabled", True) is True
    )
