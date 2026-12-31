"""Owner routing before the normal model path. Autonomous turns bypass these classifiers."""

from packages.core import file_context, goal_dialogue, patrol_dialogue, workflow_dialogue, workflow_private
from packages.core.profile_memory import ProfileError


async def controls(app, req, manage):
    result = await goal_dialogue.handle(app, req)
    if result is not None:
        return result
    if getattr(app.router, "personal", None) is app:
        return await manage(app.router, req)


async def workflow_and_documents(app, req, document_answer):
    routed = workflow_dialogue.route(app, req)
    if routed is workflow_dialogue.SCHEDULED:
        try:
            response = await patrol_dialogue.safe_handle(app, req, "qq:" + str(req.message_id))
        except ValueError as exc:
            if isinstance(exc, ProfileError) or type(exc) is ValueError:
                return str(exc)[:160]
            return "请核对时间和任务范围。"
        return response or "未能确定定时任务范围，没有立即执行。"
    if routed is not None:
        return routed
    file_context.begin(app, req)
    if response := workflow_private.route(app, req):
        return response
    if getattr(app.router, "personal", None) is app:
        return await document_answer(app.router, req)


async def autonomous_context(app, req):
    """Prepare the granted turn. A failed or revoked grant cannot run legacy actions."""
    from packages.core import agent_actions, agent_sources

    if not req.message_id:
        return "无法核对本条消息编号，未执行操作。"
    if not app.db.get_state("features", "gpt", app.settings.chatgpt_chat_enabled):
        return "GPT 聊天功能已关闭。"
    if prior := app.store.receipt("qq:" + str(req.message_id)):
        return prior
    confirmed = await agent_actions.confirm(app, req)
    if confirmed is not None:
        return confirmed
    file_context.begin(app, req)
    if req.document_files or getattr(req, "_file_wait_image", False) or getattr(req, "_file_notice", None):
        result = await agent_sources.ingest(app, req)
        if result is not None:
            return result
    req.personal = {**await app.memory.prepare(req), **(req.personal or {})}
    # Prior conversation is already available. An unquoted report is a model-selected read.
    if req.reply_message_id:
        app.dialogue.enrich(req)
