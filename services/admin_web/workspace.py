import base64
import json
import time
from contextlib import closing

from fastapi import Depends, HTTPException, Response
from packages.core import admin_group_batch, tibo_admin
from packages.core.admin_workspace import WorkspaceStore
from packages.core.group_context_history import GroupContextArchive
from packages.core.group_memory_store import GroupMemoryStore
from packages.core.profile_memory import ProfileError, number
from services.admin_web.memories import install_memory_routes, memory_view
from services.admin_web import memory_center


def install(app, settings, db, authenticated):
    from .shell import install as install_shell

    install_shell(app, settings, db, authenticated)
    from packages.core.quiz import QuizError, QuizStore

    quiz = QuizStore(settings, db)

    @app.get("/api/workspace/groups/{gid}/quiz", dependencies=[Depends(authenticated)])
    def quiz_view(gid: str, uid: str | None = None, qid: str | None = None, board: str = "wealth",
                  query: str = "", offset: int = 0, members_offset: int = 0):
        try:
            return quiz.view(gid, uid=uid, qid=qid, board=board, query=query, offset=offset,
                             members_offset=members_offset, admin=True)
        except QuizError as exc:
            raise HTTPException(exc.status, str(exc)) from None

    @app.post("/api/workspace/groups/{gid}/quiz", dependencies=[Depends(authenticated)])
    def quiz_action(gid: str, body: dict):
        op = body.get("operation_id")
        if (set(body) != {"operation_id", "action", "payload"} or not isinstance(op, str)
                or not 8 <= len(op) <= 96 or not op.isascii() or not op.isprintable()):
            raise HTTPException(422, "请检查操作编号和请求格式。")
        try:
            return quiz.manage(gid, settings.owner_qq, body["action"], body["payload"], "web:"+op)
        except QuizError as exc:
            raise HTTPException(exc.status, str(exc)) from None

    from packages.core.relay import RelayStore

    relay = RelayStore(settings, db)

    @app.get("/api/workspace/relay", dependencies=[Depends(authenticated)])
    def relay_overview():
        return call(relay.view)

    @app.get("/api/workspace/relay/reassessment", dependencies=[Depends(authenticated)])
    def relay_reassessment(offset: int = 0, limit: int = 30, recommended: bool = False):
        from packages.core.relay_reassessment import comparison_view

        return call(comparison_view, relay, offset, limit, recommended)

    @app.get("/api/workspace/relay/recent-review", dependencies=[Depends(authenticated)])
    def relay_recent_review(offset: int = 0, limit: int = 20, recommended: bool = False, unrated: bool = False):
        from packages.core.relay_reassessment import comparison_view

        return call(comparison_view, relay, offset, limit, recommended, recent=True, unrated=unrated)

    @app.get("/api/workspace/relay/items", dependencies=[Depends(authenticated)])
    def relay_library(
        gid: str = "",
        kind: str = "",
        query: str = "",
        offset: int = 0,
        limit: int = 40,
        sort: str = "recent",
        category: str = "",
        intake_model: str = "",
        intake_origin: str = "",
        review_status: str = "",
        outbound_model: str = "",
        intake_min: int | None = None,
        intake_max: int | None = None,
        outbound_min: int | None = None,
        outbound_max: int | None = None,
        manual_status: str = "",
        divergence: str = "",
        queue_status: str = "",
        queue_statuses: str = "",
        context_only: bool = False,
        excluded_only: bool = False,
        failed_only: bool = False,
        archived_only: bool = False,
        delivery_status: str = "",
    ):
        q_list = [x.strip() for x in queue_statuses.split(",") if x.strip()][:20] if queue_statuses else None
        result = call(
            relay.items,
            gid,
            kind,
            query,
            offset,
            limit,
            sort,
            category,
            intake_model=intake_model,
            intake_origin=intake_origin,
            review_status=review_status,
            outbound_model=outbound_model,
            intake_min=intake_min,
            intake_max=intake_max,
            outbound_min=outbound_min,
            outbound_max=outbound_max,
            manual_status=manual_status,
            divergence=divergence,
            queue_status=queue_status,
            queue_statuses=q_list,
            context_only=context_only,
            excluded_only=excluded_only,
            failed_only=failed_only,
            archived_only=archived_only,
            delivery_status=delivery_status,
        )
        result.setdefault("reviewed", 0)
        return result

    @app.get("/api/workspace/relay/rescore-estimate", dependencies=[Depends(authenticated)])
    def relay_rescore_estimate(ids: str = "", stage: str = "intake", model: str = "qwen"):
        item_ids = list(dict.fromkeys(x.strip() for x in ids.split(",") if x.strip()))[:20]
        batch_size = (relay.view().get("v2") or {}).get("outbound_batch_size" if stage != "intake" else "intake_batch_size", 4)
        batches = (len(item_ids) + max(1, batch_size) - 1) // max(1, batch_size) if item_ids else 0
        if stage == "compare":
            return {"items": len(item_ids), "stage": stage, "estimated_requests": batches * 2, "qwen_requests": batches, "gpt_requests": batches,
                    "optional_qwen_checks": batches}
        return {
            "items": len(item_ids),
            "stage": stage,
            "model": model,
            "estimated_requests": batches,
            "qwen_requests": batches if model == "qwen" else 0,
            "optional_qwen_checks": batches if model == "qwen" and stage == "intake" else 0,
            "gpt_requests": batches if model == "gpt" else 0,
        }

    @app.get("/api/workspace/relay/review-queue", dependencies=[Depends(authenticated)])
    def relay_review_queue(offset: int = 0, limit: int = 20):
        return call(relay.review_queue, offset, limit)

    @app.get("/api/workspace/relay/queue", dependencies=[Depends(authenticated)])
    def relay_queue(gid: str = "", status: str = "", tier: str = "", limit: int = 60):
        return call(relay.queue_view, gid, status, tier, limit)

    @app.get("/api/workspace/relay/catchup-preview", dependencies=[Depends(authenticated)])
    def relay_catchup_preview(rule_id: str, target: str = ""):
        return call(relay.catchup_preview, rule_id, target)

    @app.get("/api/workspace/relay/image/{gid}/{key}", dependencies=[Depends(authenticated)])
    def relay_image(gid: str, key: str):
        raw, mime = call(relay.image, gid, key)
        return Response(raw, media_type=mime)

    @app.post("/api/workspace/relay/{action}", dependencies=[Depends(authenticated)])
    def relay_action(action: str, body: dict):
        return call(relay.action, action, body)

    store = WorkspaceStore(settings, db)
    group_memory = GroupMemoryStore(settings, db)
    group_archive = GroupContextArchive(settings, db, memory_store=group_memory)

    def call(function, *args, **kwargs):
        try:
            return function(*args, **kwargs)
        except ProfileError as exc:
            raise HTTPException(exc.status, str(exc)) from None

    @app.get("/api/workspace/groups", dependencies=[Depends(authenticated)])
    async def groups():
        return store.groups()

    @app.get("/api/workspace/groups/batch", dependencies=[Depends(authenticated)])
    def group_batch(ids: str):
        return call(admin_group_batch.preview, store, ids.split(","))

    @app.get("/api/workspace/groups/{gid}", dependencies=[Depends(authenticated)])
    async def group(gid: str):
        return call(store.group, gid)

    @app.get("/api/workspace/groups/{gid}/members", dependencies=[Depends(authenticated)])
    async def members(gid: str, query: str = "", offset: int = 0):
        return call(store.members, gid, query, offset)

    from packages.core.personal_delivery import put, route, state
    owner_scope = settings.bot_qq, settings.owner_qq

    @app.get("/api/workspace/queries", dependencies=[Depends(authenticated)])
    def queries():
        from apps.qqbot.registry import load_plugins

        with closing(db.connect()) as conn:
            return {"items": [
                {**spec.manifest(), "private": plugin.private_only or plugin.owner_only,
                 "enabled": spec.enabled(conn, settings, plugin)}
                for plugin in load_plugins() for spec in plugin.previews
            ]}

    @app.get("/api/workspace/tibo", dependencies=[Depends(authenticated)])
    def tibo_history(status: str = "", offset: int = 0, limit: int = 12):
        return call(tibo_admin.history, db, status, offset, limit)

    @app.get("/api/workspace/tibo/{post_id}", dependencies=[Depends(authenticated)])
    def tibo_detail(post_id: str):
        return call(tibo_admin.detail, db, post_id)

    @app.get("/api/workspace/models", dependencies=[Depends(authenticated)])
    def models(scope: str = "global", days: int = 7):
        from packages.core.model_center.routing import dashboard

        return call(dashboard, settings, db, scope, days)

    @app.get("/api/workspace/models/usage", dependencies=[Depends(authenticated)])
    def model_usage(scope: str="global", days: int=7, task: str="", provider: str="", model: str=""):
        from packages.core.model_center import stats

        return call(stats.usage, settings, db, scope, days, task=task, provider=provider, model=model)

    @app.get("/api/workspace/models/limits", dependencies=[Depends(authenticated)])
    def model_limits():
        from packages.core.model_center import stats

        return call(stats.limits, settings, db)

    @app.post("/api/workspace/models/preview", dependencies=[Depends(authenticated)])
    def models_preview(body: dict):
        from packages.core.model_center.changes import preview
        return call(preview, settings, db, body)

    @app.get("/api/workspace/global", dependencies=[Depends(authenticated)])
    async def global_view():
        data = store.global_view()
        with closing(db.connect()) as c:
            if route(c, settings) and owner_scope == (settings.bot_qq, settings.owner_qq):
                data["bot_management"] = dict(enabled=state(c, "features", "bot_management", True),
                                              revision=state(c, "bot_controls", "revision", 0))
        return data

    @app.post("/api/workspace/bot-management", dependencies=[Depends(authenticated)])
    def change_management(body: dict):
        if (set(body) != {"enabled", "revision"} or type(body["enabled"]) is not bool
                or type(body["revision"]) is not int):
            raise HTTPException(422, "请选择有效设置。")
        with db.transaction() as c:
            if not route(c, settings) or owner_scope != (settings.bot_qq, settings.owner_qq):
                raise HTTPException(403, "当前主人身份已变化。")
            if state(c, "bot_controls", "revision", 0) != body["revision"]:
                raise HTTPException(409, "设置已变更，请刷新后重试。")
            put(c, "features", "bot_management", body["enabled"])
            put(c, "bot_controls", "revision", body["revision"] + 1)
        return {"ok": True}

    @app.get("/api/workspace/tasks", dependencies=[Depends(authenticated)])
    async def tasks(group: str = "0", query: str = "", provider: str = "", state: str = "", offset: int = 0):
        return call(store.tasks, group, query, provider, state, offset)

    @app.get("/api/workspace/reminders", dependencies=[Depends(authenticated)])
    async def reminders():
        return store.reminders()

    @app.get("/api/workspace/events", dependencies=[Depends(authenticated)])
    async def events():
        return store.cache("events")

    @app.get("/api/workspace/cs-directory", dependencies=[Depends(authenticated)])
    async def cs_directory():
        return store.cs_directory()

    def _require_allowed_group(gid: str) -> int:
        parsed = number(gid)
        allowed = db.get_state("access", "groups", settings.group_ids) or []
        if parsed not in allowed:
            raise HTTPException(403, "此群未获准。")
        return parsed

    install_memory_routes(app, authenticated, store, group_memory, call)
    memory_center.install(app, authenticated, store, group_memory, group_archive, call,
                          "/api/workspace/groups/{gid}/memories")

    @app.get("/api/workspace/groups/{gid}/memories", dependencies=[Depends(authenticated)])
    def group_memories(gid: str, query: str = "", category: str = "", offset: int = 0,
                       member: str | None = None, member_query: str = "", member_offset: int = 0):
        if not 0 <= offset <= 100000 or len(query) > 80 or len(category) > 24:
            raise HTTPException(422, "搜索条件无效。")
        return call(memory_view, store, group_archive, group_memory, gid, member=member,
                    member_query=member_query, member_offset=member_offset,
                    query=query, category=category, offset=offset)

    @app.post("/api/workspace/groups/{gid}/memories/clear-short", dependencies=[Depends(authenticated)])
    async def clear_short_memories(gid: str):
        group_id = call(_require_allowed_group, gid)
        with db.transaction() as conn:
            call(_require_allowed_group, gid)
            group_archive.reset_group(group_id, conn=conn, clear_long_term=False)
        return {"ok": True}

    @app.post("/api/workspace/groups/{gid}/memories/clear-long", dependencies=[Depends(authenticated)])
    async def clear_long_memories(gid: str):
        group_id = call(_require_allowed_group, gid)
        with db.transaction() as conn:
            call(_require_allowed_group, gid)
            group_memory.reset_group(group_id, conn=conn)
        return {"ok": True}

    @app.delete("/api/workspace/groups/{gid}/memories/{memory_id}", dependencies=[Depends(authenticated)])
    async def delete_long_memory(gid: str, memory_id: int, version: int | None = None):
        group_id = call(_require_allowed_group, gid)
        if not group_memory.delete_item(group_id, memory_id, expected_version=version):
            if version is not None:
                raise HTTPException(409, "这条记忆已变更，请刷新后重新确认。")
            raise HTTPException(404, "记忆条目不存在。")
        return {"ok": True}

    @app.get("/api/workspace/artifacts/{identifier}/image", dependencies=[Depends(authenticated)])
    async def artifact(identifier: str):
        with closing(db.connect()) as conn:
            row = conn.execute(
                "SELECT payload FROM admin_artifacts WHERE bot=? AND id=? AND created_at>?",
                (settings.bot_qq, identifier, time.time() - 3600),
            ).fetchone()
        if not row:
            raise HTTPException(404, "预览已过期，请重新查询。")
        from apps.qqbot.registry import load_plugins
        from packages.core.admin_workspace import require_preview
        value = json.loads(row[0])
        with closing(db.connect()) as conn:
            call(require_preview, conn, settings, load_plugins(), value)
        if not value.get("image"):
            raise HTTPException(404, "结果中没有图片。")
        image = base64.b64decode(value["image"])
        mime = (
            "image/gif"
            if image.startswith(b"GIF")
            else "image/jpeg"
            if image.startswith(b"\xff\xd8")
            else "image/png"
        )
        return Response(image, media_type=mime)
