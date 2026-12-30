"""The summary is informational. Controls remain on their original authenticated routes."""

from fastapi import HTTPException

from packages.core.profile_memory import ProfileError
from packages.tasks.query import TaskQuery


def install_tasks(app, settings, db, store, auth, base):
    query = TaskQuery(settings, db, store)

    @app.get(base + "/tasks", dependencies=auth)
    def tasks(group: str = "0", category: str = "", stage: str = "", offset: int = 0):
        try:
            return query.page(group=group, category=category, stage=stage, offset=offset)
        except ProfileError as e:
            raise HTTPException(e.status, str(e)) from None
