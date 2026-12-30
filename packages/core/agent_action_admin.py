"""Owner tool adapters for the same scoped, receipt-bound QQ administration service."""

from __future__ import annotations

import asyncio

from . import bot_management as ledger, bot_management_actions as actions, bot_management_planner as planner
from . import agent_mode, reasoning_policy
from .admin_catalog import INDEX, render
from .admin_management import FEATURES
from .admin_workspace import OPERATIONS, validate_operation, workspace
from .profile_memory import number


def _router(turn):
    router = turn.app.router
    if not ledger.allowed(router, turn.req):
        raise ValueError("机器人管理未启用或授权已变化。")
    if not getattr(router, "bot_admin_lock", None):
        router.bot_admin_lock = asyncio.Lock()
        ledger.install(router)
    return router


def _fields(action):
    if action in OPERATIONS:
        required, optional, _ = OPERATIONS[action]
        return sorted(required), sorted(optional)
    if action in actions.QUEUED:
        fields = INDEX[action]["fields"]
        return (
            [f["name"] for f in fields if f["required"]],
            [f["name"] for f in fields if not f["required"]],
        )
    return {
        "feature": (["feature", "enabled"], []),
        "bot.tier": (["changes"], ["group"]),
        "bot.delivery": (["notice"], []),
    }[action]


async def discover(turn, args):
    router = _router(turn)
    query = args.get("query", "").casefold()
    titles = actions.search_admin_actions(router)
    supported = {k: titles[k] for k in actions.QUEUED}
    supported.update(actions.LABELS)
    items = []
    for key, title in sorted(supported.items()):
        if query not in (key + title).casefold():
            continue
        required, optional = _fields(key)
        items.append(dict(action=key, title=title, required=required, optional=optional))
    return dict(
        ok=True,
        data=dict(actions=items, features=FEATURES if not query or query in ("feature", "功能") else {}),
    )


async def query(turn, args):
    router = _router(turn)
    store = workspace(router)
    kind = args["kind"]
    if kind == "groups":
        groups = store.groups()
        data = dict(stale=groups["stale"], groups=groups["items"])
    elif kind == "configuration":
        gid = store.require_group(args["group"])
        data = planner.get_bot_configuration(router, gid)
    elif kind == "members":
        data = store.members(store.require_group(args["group"]), args.get("query", ""))
    elif kind == "profile":
        gid = store.require_group(args["group"])
        uid = store.require_member(gid, args["user"])
        data = planner._profile(router, gid, uid)
    elif kind == "features":
        data = store.flags()
    elif kind == "models":
        data = dict(
            default=store.backends.default(),
            private=store.backends.private_override() or "default",
            reasoning=actions.current(router, actions.change("bot.tier")),
        )
    elif kind == "health":
        data = await planner.get_bot_health(router)
    elif kind == "result":
        data = planner.get_admin_result(router, args["id"])
    else:
        raise ValueError("请选择管理查询类型。")
    if not turn.allowed() or not ledger.allowed(router, turn.req):
        raise ValueError("管理授权已变化。")
    return dict(ok=True, data=data)


def _typed(action, params):
    if type(params) is not dict or action not in actions.LABELS.keys() | actions.QUEUED:
        raise ValueError("不支持此管理操作，请先查操作目录。")
    required, optional = _fields(action)
    if not set(required) <= params.keys() or params.keys() - set(required + optional):
        raise ValueError("请核对目录中的必填和可选字段。")
    if action in actions.QUEUED:
        _, _, params = render(action, params)
    elif action == "feature":
        if params["feature"] not in FEATURES or type(params["enabled"]) is not bool:
            raise ValueError("请指定有效功能和布尔开关。")
    elif action == "bot.tier":
        if "group" in params:
            number(params["group"])
        changes = params["changes"]
        if (
            not isinstance(changes, dict)
            or not changes
            or not all(reasoning_policy.check(k, v) for k, v in changes.items())
        ):
            raise ValueError("推理档位无效。")
    elif action == "bot.delivery":
        params = dict(notice=number(params["notice"]))
    else:
        validate_operation(action, params, True)
        if "changes" in params and (type(params["changes"]) is not dict or not params["changes"]):
            raise ValueError("请指定修改字段。")
        if action == "ui.model.backend" and params["scope"] not in {"global", "private"}:
            raise ValueError("请指定全局或私聊。")
        if action.startswith(("ui.group.", "ui.member.", "ui.cs.")):
            number(params["group"])
    return actions.change(action, **params)


async def preview(turn, args):
    router = _router(turn)
    async with router.bot_admin_lock:
        if not turn.allowed() or not ledger.allowed(router, turn.req):
            raise ValueError("管理授权已变化。")
        step = _typed(args["action"], args["params"])
        step["agent_revision"] = agent_mode.autonomous_revision(router.settings, router.db)
        stamp = actions.snapshot(router, [step])
        line = actions.describe(router, step)
        if len(line) > 2600 or any(c in line for c in ("\n", "\r", "\x00", "[CQ:")):
            raise ValueError("无法完整显示管理预览，请核对参数。")
        ttl = 90 if step["action"] == "ui.group.reset" else ledger.WINDOW
        key = ledger.new(router, turn.req, [step], stamp, preview=True, window=ttl)
        turn.req.management_receipt = key
        return dict(
            ok=True,
            pending=True,
            receipt=f"请核对以下操作，尚未执行。\n{line}\n"
            f"{ttl} 秒内回复「确认管理 {key}」或「取消管理 {key}」，也可引用本条回复「确认」。",
        )
