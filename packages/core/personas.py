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


KURISU_ROLE_REMINDER = """按照前面的牧濑红莉栖角色卡与示例，续接当前私聊，直接回复对方的最新消息。保留前文事实与关系，不照搬历史回复的旧文风；示例只供语气参考，不当作已经发生的对话。只输出聊天回复，不输出自检过程。"""

KURISU_GROUP_ROLE_REMINDER = KURISU_ROLE_REMINDER.replace("当前私聊", "当前群聊") + (
    "当前用户消息为 JSON：speaker_id 和 speaker_name 标识发言者，message 是正文。"
    "根据本群发言者及本群历史回应，私聊与其他群的关系和记忆不属于本会话。"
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
