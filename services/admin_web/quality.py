"""Small owner-scoped quality controls. No model call and no raw turn data."""

from contextlib import closing

from fastapi import Depends, HTTPException

from packages.core import agent_quality as quality
from packages.core.personal_delivery import route, state, put
from packages.core.private_hybrid import configured
from packages.core.private_memory import PrivateMemory
from packages.core.profile_memory import ProfileError


def install(app, settings, db, authenticated):
    if not configured(settings):
        return
    scope = (settings.bot_qq, settings.owner_qq)
    quality.install(db)
    memory = PrivateMemory(settings, db)
    base = "/api/workspace/agent/quality"

    def check(c):
        if scope != (settings.bot_qq, settings.owner_qq) or not route(c, settings):
            raise HTTPException(403, "私人助手身份已变更。")

    switches = ("chat_preflight_retry", "workflow_combinations", "patrol_simulation")

    @app.get(base + "-trends", dependencies=[Depends(authenticated)])
    def trends():
        from packages.core.quality_trends import dashboard

        with closing(db.connect()) as c:
            check(c)
            controls = {key: state(c, "features", key, True) is True for key in switches}
            controls["revision"] = state(c, "quality_rollout", "revision", 0)
        data = dashboard(settings, db)
        if not data:
            raise HTTPException(403, "当前主人身份已变化。")
        return dict(data, controls=controls)

    @app.post(base + "-trends", dependencies=[Depends(authenticated)])
    def configure(body: dict):
        if (set(body) != {"key", "value", "revision"} or body["key"] not in switches
                or type(body["value"]) is not bool or type(body["revision"]) is not int):
            raise HTTPException(422, "开关或版本无效。")
        with db.transaction() as c:
            check(c)
            revision = state(c, "quality_rollout", "revision", 0)
            if revision != body["revision"]:
                raise HTTPException(409, "设置已有变化，请刷新后重试。")
            put(c, "features", body["key"], body["value"])
            put(c, "quality_rollout", "revision", revision + 1)
        return {"revision": revision + 1}

    @app.get(base, dependencies=[Depends(authenticated)])
    def show(offset: int = 0):
        if not 0 <= offset <= 1000000:
            raise HTTPException(422, "分页参数无效。")
        with closing(db.connect()) as c:
            c.execute("BEGIN")
            check(c)
            return quality.dashboard(c, settings, offset)

    @app.post(base + "/settings", dependencies=[Depends(authenticated)])
    def config(body: dict):
        if (
            len(body) != 1
            or not body.keys() <= {"quality", "weekly_quality"}
            or type(next(iter(body.values()))) is not bool
        ):
            raise HTTPException(422, "无效的反馈设置。")
        key = f"{scope[0]}:{scope[1]}"
        with db.transaction() as c:
            check(c)
            values = state(c, "personal_delivery", key, {})
            put(c, "personal_delivery", key, {**values, **body})
        return {"ok": True}

    @app.post(base + "/{identifier}/undo", dependencies=[Depends(authenticated)])
    def undo(identifier: int):
        with closing(db.connect()) as c:
            check(c)
        if not 0 < identifier < 2**63:
            raise HTTPException(422, "反馈编号无效。")
        try:
            quality.undo(settings, db, memory, identifier)
        except (ValueError, ProfileError) as exc:
            raise HTTPException(409, str(exc)) from None
        return {"ok": True}
