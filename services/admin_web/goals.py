"""Owner console for adaptive goals. Only the bot executes scheduled work."""

from typing import Annotated, Literal

from fastapi import HTTPException, Path
from pydantic import BaseModel, ConfigDict, Field

from packages.core.goal_store import Goals

GoalId = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,80}$")]
Version = Annotated[int, Field(ge=1, lt=2**63)]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Preview(Input):
    spec: dict


class Save(Preview):
    request_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{8,80}$")
    id: GoalId | None = None
    version: Version | None = None


class Selection(Input):
    id: GoalId
    version: Version


class Control(Selection):
    action: Literal["approve", "pause", "resume", "check", "cancel", "complete"]
    confirmed_unknown: bool = False


class Decision(Selection):
    draft_id: GoalId
    action: Literal["confirm", "ignore"]


class Resolution(Selection):
    event_id: GoalId
    event_version: Version
    evidence_id: GoalId


class Toggle(Input):
    enabled: bool
    revision: int = Field(ge=0, lt=2**63)


def invoke(operation, *args, **kwargs):
    try:
        return operation(*args, **kwargs)
    except PermissionError:
        raise HTTPException(403, "授权已变化，请核对当前目标。") from None
    except ValueError as exc:
        raise HTTPException(422, str(exc)[:180]) from None
    except (TypeError, KeyError, OverflowError):
        raise HTTPException(422, "请检查目标、授权范围与时间。") from None


def install_goals(app, settings, db, store, auth, base):
    service = Goals(settings, db, store)
    root = base + "/goals"

    @app.get(root, dependencies=auth)
    def overview():
        return invoke(service.overview)

    @app.get(root + "/{gid}", dependencies=auth)
    def detail(gid: Annotated[GoalId, Path()]):
        return invoke(service.detail, gid)

    @app.post(root + "/preview", dependencies=auth)
    def preview(body: Preview):
        return {"spec": invoke(service.preview, body.spec)}

    @app.post(root + "/save", dependencies=auth)
    def save(body: Save):
        if (body.id is None) != (body.version is None):
            raise HTTPException(422, "请选择当前目标版本。")
        return invoke(
            service.create,
            body.spec,
            "goal-web:" + body.request_id,
            goal_id=body.id,
            version=body.version,
        )

    @app.post(root + "/control", dependencies=auth)
    def control(body: Control):
        return invoke(
            service.control,
            body.id,
            body.version,
            body.action,
            confirmed_unknown=body.confirmed_unknown,
        )

    @app.post(root + "/toggle", dependencies=auth)
    def toggle(body: Toggle):
        invoke(service.toggle, body.enabled, body.revision)
        return {"ok": True}

    @app.post(root + "/decide", dependencies=auth)
    def decide(body: Decision):
        return {"receipt": invoke(service.decide, body.id, body.version, body.draft_id, body.action)}

    @app.post(root + "/resolve", dependencies=auth)
    def resolve(body: Resolution):
        return {
            "receipt": invoke(
                service.resolve,
                body.id,
                body.version,
                body.event_id,
                body.event_version,
                body.evidence_id,
            )
        }

    @app.post(root + "/simulate", dependencies=auth)
    def simulate(body: Selection):
        return invoke(service.simulate, body.id, body.version)
