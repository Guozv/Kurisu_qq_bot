"""Authenticated group feedback review. No free-form rule or prompt fields."""
from typing import Literal

from fastapi import Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, StrictBool

from packages.core.interaction import InteractionStore
from packages.core.profile_memory import ProfileError


class _Switch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: Literal["relations", "feedback"]
    enabled: StrictBool


class _Review(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["approve", "reject", "revoke"]


def install(app, settings, db, authenticated):
    store = InteractionStore(settings, db)
    path = "/api/workspace/groups/{gid}/interaction"
    access = [Depends(authenticated)]

    def call(function, *args):
        try:
            return function(*args)
        except ProfileError as exc:
            raise HTTPException(exc.status, str(exc)) from None

    @app.get(path, dependencies=access)
    def group_interaction(gid: str, offset: int = Query(0, ge=0, le=100000),
                          relation_offset: int = Query(0, ge=0, le=100000)):
        return call(store.view, gid, offset, relation_offset)

    @app.post(path + "/switch", dependencies=access)
    def set_interaction(gid: str, changes: _Switch):
        call(store.set_enabled, gid, changes.key, changes.enabled)
        return {"ok": True}

    @app.post(path + "/feedback/{identifier}", dependencies=access)
    def review_feedback(gid: str, identifier: str, changes: _Review):
        call(store.review, gid, identifier, changes.action)
        return {"ok": True}
