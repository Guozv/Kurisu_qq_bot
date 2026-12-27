"""Private memory and project controls, available only to the logged-in owner."""

from typing import Literal

from fastapi import Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from packages.core.private_memory import PrivateMemory
from packages.core.profile_memory import ProfileError


class _Command(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _Policy(_Command):
    changes: dict[str, StrictBool]
    revision: StrictInt = Field(ge=0)


class _Project(_Command):
    action: Literal["create", "edit", "switch", "merge", "archive", "restore", "delete", "confirm"]
    project: StrictInt = Field(default=0, ge=0, lt=2**63)
    name: str = Field(default="", max_length=64)
    keywords: list[str] = Field(default_factory=list, max_length=16)
    target: StrictInt = Field(default=0, ge=0, lt=2**63)
    version: StrictInt | None = Field(default=None, ge=1)
    confirmed: StrictBool = False


class _Record(_Command):
    action: Literal["create", "edit", "confirm", "move", "forget", "clear"]
    item: StrictInt = Field(default=0, ge=0, lt=2**63)
    project: StrictInt | None = Field(default=None, ge=0, lt=2**63)
    kind: Literal["working", "episode", "semantic", "procedure"] = "semantic"
    text: str = Field(default="", max_length=600)
    version: StrictInt | None = Field(default=None, ge=0)
    confirmed: StrictBool = False


def install(app, settings, db, authenticated):
    from services.admin_web.documents import install as install_documents

    store = PrivateMemory(settings, db)
    install_documents(app, settings, db, authenticated, store)
    base = "/api/workspace/agent/memory"
    owner = [Depends(authenticated)]

    def call(fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except ProfileError as exc:
            raise HTTPException(exc.status, str(exc)) from None

    @app.get(base, dependencies=owner)
    def list_records(
        project: int | None = Query(default=None, ge=0, lt=2**63),
        offset: int = Query(0, ge=0, le=100000),
        status: str = Query("", max_length=20),
    ):
        return call(store.view, project=project, offset=offset, status=status)

    @app.get(base + "/{item}/history", dependencies=owner)
    def history(item: int):
        return {"items": call(store.history, item)}

    @app.post(base + "/policy", dependencies=owner)
    def policy(changes: _Policy):
        call(store.configure, **changes.model_dump())
        return {"ok": True}

    @app.post(base + "/projects", dependencies=owner)
    def mutate_project(body: _Project):
        if body.action == "create" and not body.confirmed:
            raise HTTPException(409, "请确认项目名称及归属。")
        return {"id": call(store.project, **body.model_dump())}

    @app.post(base + "/records", dependencies=owner)
    def mutate_record(body: _Record):
        return {"id": call(store.record, **body.model_dump())}

    @app.post(base + "/search", dependencies=owner)
    def search(body: dict):
        # Query text stays out of request URLs and is never sent to a model.
        if set(body) - {"query", "project", "status", "offset"} or not isinstance(body.get("query"), str):
            raise HTTPException(422, "查询参数无效。")
        if not isinstance(body.get("status", ""), str):
            raise HTTPException(422, "筛选状态无效。")
        return call(store.view, **body)
