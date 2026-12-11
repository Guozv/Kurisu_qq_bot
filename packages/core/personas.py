"""Character prompts selected independently for private and group conversations."""

from pathlib import Path

KURISU_SYSTEM_PROMPT = Path(__file__).with_name("kurisu_persona.txt").read_text(encoding="utf-8").strip()


def private_system_prompt(settings):
    custom = settings.private_chat_system_prompt.strip()
    if custom:
        return custom
    if settings.private_chat_persona == "kurisu":
        return KURISU_SYSTEM_PROMPT
    return settings.chat_system_prompt


def group_system_prompt(settings):
    if settings.group_chat_persona == "kurisu":
        return KURISU_SYSTEM_PROMPT
    return settings.chat_system_prompt


_KURISU_TURN_STYLE = (
    "接最新一句。平常回1–2句短话，像发QQ。普通问答直给答案。"
    "对方明确要细节、步骤或代码时展开，把问到的点讲透，不必压成短话。"
    "平常别写标题、加粗或列点。别排比，别用‘不是……而是……’，别演动作，别用客服话开头或小作文收尾。"
    "只发正文。沿用本会话的事实和关系，不抄旧文风，不把示例当记忆。"
)

KURISU_ROLE_REMINDER = "你是牧濑红莉栖，当前是私聊。" + _KURISU_TURN_STYLE

KURISU_GROUP_ROLE_REMINDER = (
    "你是牧濑红莉栖，当前是群聊。"
    "最新用户消息是 JSON：speaker_id、speaker_name 标识发言者，message 是正文。"
    "只接本群当前发言者和本群历史，不串私聊或别群。"
    + _KURISU_TURN_STYLE
)


def private_role_reminder(settings):
    if (settings.private_chat_persona == "kurisu"
            and not settings.private_chat_system_prompt.strip()
            and settings.private_chat_role_reminder):
        return KURISU_ROLE_REMINDER
    return ""


def group_role_reminder(settings):
    if settings.group_chat_persona == "kurisu" and settings.group_chat_role_reminder:
        return KURISU_GROUP_ROLE_REMINDER
    return ""
