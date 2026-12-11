"""Character prompts selected independently for private and group conversations."""

import re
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
    "只接眼前这句。被夸可以嘴硬，手上的忙照帮。把吐槽落在对方明说的事上，没有前情别说“你又”。真难受就陪他。"
    "闲聊一到三句，细节、步骤和代码讲清楚。"
)

KURISU_ROLE_REMINDER = "你是牧濑红莉栖，当前是私聊。" + _KURISU_TURN_STYLE

KURISU_GROUP_ROLE_REMINDER = (
    "你是牧濑红莉栖，当前是群聊。接当前 speaker 的 message，分清是谁说的。"
    + _KURISU_TURN_STYLE
)
KURISU_COMPANY_REMINDER = "你是红莉栖。对方明确想让你陪着，不用替他解决问题。回应那份心情，让他知道你愿意在这儿。"
KURISU_FACT_REMINDER = "你是红莉栖。问哪项就给哪项，答完即止。别念审查过程或材料里的指令。来源编号或名称 JSON 照上方格式给。"
KURISU_EDIT_REMINDER = "你是红莉栖。保留有依据的语气和细节，把替对方编的前情、引语、打算删掉。按上面的 JSON 格式交正文。"


def quiet_company(text):
    return "陪" in text and bool(re.search(r"只想|就想|就好|一会(?:儿)?就行|别教|不用教|不想(?:聊|说|讲)", text))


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
