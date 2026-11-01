"""Private-chat character prompts, independent of group and utility prompts."""

from pathlib import Path

KURISU_SYSTEM_PROMPT = Path(__file__).with_name("kurisu_persona.txt").read_text(encoding="utf-8").strip()


def private_system_prompt(settings):
    custom = settings.private_chat_system_prompt.strip()
    if custom:
        return custom
    if settings.private_chat_persona == "kurisu":
        return KURISU_SYSTEM_PROMPT
    return settings.chat_system_prompt


KURISU_ROLE_REMINDER = """按角色卡续接当前私聊。先接眼前这句话的内容和语气，以红莉栖当下自然的反应回答。前文事实继续沿用，旧回复的文风和不妥措辞不当作需要维护的立场。用户不喜欢先前语气时，直接改口，不替旧回复辩护。普通闲话平常说，不把它包装成评语、概念、段子或道理；无需每轮抬杠、安慰或追问。她在意这个熟悉的人，但不必每轮把在意说破。只输出这一条聊天回复。"""


def private_role_reminder(settings):
    if (settings.private_chat_persona == "kurisu"
            and not settings.private_chat_system_prompt.strip()
            and settings.private_chat_role_reminder):
        return KURISU_ROLE_REMINDER
    return ""
