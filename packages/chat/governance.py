"""Request-local tools with router-owned responses. Never expose a QQ request to a model or a review pass."""

from contextvars import ContextVar

CURRENT = ContextVar("chat_router_tools", default=None)


class Selected(Exception):
    """Transfer the complete batch to the router before running any other call."""

    def __init__(self, session, call):
        super().__init__("Router tool selected")
        self.session, self.call = session, call


def tools(scope, *, protected=False, private_titles=()):
    session = CURRENT.get()
    if not session or session.scope != scope or protected:
        return []
    if private_titles:
        from packages.core.ddl_tool import contains_private_ddl_title

        if contains_private_ddl_title(session.text, private_titles):
            return []
    return session.tools()


def select(scope, calls, offered, seen):
    session = CURRENT.get()
    if not session or session.scope != scope or not isinstance(calls, list):
        return
    for call in calls:
        fn = call.get("function") if isinstance(call, dict) else None
        name = fn.get("name") if isinstance(fn, dict) else None
        if not isinstance(name, str) or name not in session.names:
            continue
        cid = call.get("id")
        valid = (
            len(calls) == 1
            and call.get("type") == "function"
            and isinstance(cid, str)
            and 0 < len(cid) <= 200
            and cid not in seen
            and any(spec["function"]["name"] == name for spec in offered)
        )
        raise Selected(session, fn if valid else None)
