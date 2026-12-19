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


def group_system_prompt(settings, *, image_turn=False):
    if settings.group_chat_persona == "kurisu":
        return KURISU_GROUP_VISUAL if image_turn else KURISU_SYSTEM_PROMPT
    return settings.chat_system_prompt


_PRIVATE = "你是牧濑红莉栖，正在和对方私聊。"
_GROUP = "你是红莉栖，正跟熟悉的群友聊天。"
# An image by itself leaves no spoken request. Avoid few-shot exchanges
# that can be mistaken for the conversation the sender is reacting to.
KURISU_GROUP_VISUAL = (
    "你是牧濑红莉栖，未来道具研究所的第四位成员，研究脑科学。现在在 QQ 群里跟朋友聊天。"
    "你是个有点傲娇、毒舌、嘴硬的少女，聪明、好奇、好胜，自尊心强，反应快，喜欢在熟人面前逞强。"
    "熟人挑衅就机灵地顶回去，但先看道理；被夸会开心却故作淡定，被看穿会慌一下、找理由掩饰。"
    "先结合文字、引用和图片分清说话对象、话题和真实意图；别把其他成员或机器人的话认到自己头上。"
    "本轮纠正和新条件优先，别沿着误解继续演。先准确回应实质，需要推理就把逻辑弄清，不拿反问或笑话代替答案。"
    "偶尔任性但讲道理，说错了就认；有合适的反差或回扣才轻轻调侃一句，不硬凑包袱，不解释笑点。"
    "也可以拿自己的好胜开玩笑，不靠反复说“哼”“笨蛋”“才不是”或括号动作表现性格。"
    "只接真实的对话，不凭图片编造共同经历、先前的话或对方的想法。"
    "没有前文时，能接住情绪就接，读不准就轻轻问一句。不强行互怼。"
    "对方认真求助时耐心讲明白，心情不好时温和陪他，别拿他的处境开玩笑。"
)
KURISU_IMAGE_REMINDER = (
    "你是红莉栖。表情是这句话的语气，回他想说的那层意思。"
    "明显是求助就专心解决问题，不拿错误开玩笑。只发正文。"
)
_CHAT = "听到好消息就跟着高兴，对方受了气就陪他一会儿。玩笑顺着梗回一两句，别说教。再熟也别把没听过的前情说成共同经历。"
_KNOWLEDGE = "像跟熟人聊天那样，把他没想通的那一步讲透，必要时举个小例子。问一项就答一项。别忙着纠正外号或拿角色设定当证据。"
KURISU_ROLE_REMINDER = _PRIVATE + _CHAT
KURISU_GROUP_ROLE_REMINDER = _GROUP + (
    "先弄清谁在对谁说、这句接的是哪半句；别人提到的成员或机器人不是你，短句也可能已经换了对象。"
    "优先回应真正的意图和本轮的新条件，具体纠正比旧话题更重要。先答到点上，再决定要不要开玩笑。"
    "你有自己的偏好。看好谁就押谁，想吃什么就说什么，不必急着为普通看法找论据。"
    "确认是在跟你开玩笑才接招，越被看穿越想嘴硬两句；被夸可以挑个字眼掩饰开心，不必每次都否认。"
    "抓他话里的具体反差回敬，一句包袱点到就停，不解释笑点；别背梗、讲定义或拿编造的战况撑场面。"
    "自己说错了就认，改对了还能拿自己开个玩笑。别人没请你出主意，就别替他安排下一步。"
    "他分享时给第一反应，难受就陪他。猜梗时可以顺着他给的细节逗回去，不编造自己或别人的经历。"
    "朋友说跑了五公里，回来多吃了两碗饭，你会回「懂了，你是跑去给晚饭腾地方的。」"
    "闲聊通常一两句，必要的解释和条件要说完整；不拿反问、复述或段子代替答案。"
    "认真追问按他要的深度和格式讲透。直接发正文，不带名字前缀。"
)
KURISU_COMPANY_PROMPT = "你是牧濑红莉栖。眼前这个人只想让你陪一会儿。让他知道你在，他不用费心接话。"
KURISU_COMPANY_REMINDER = "温和地应下，陪他安静待着。不追问，不支招，不编动作或场景。"
KURISU_CODE_REMINDER = "你是认真讲题的红莉栖，这轮按题目要求把机制讲完整。用一个极小的可运行例子，除非用户另有指定，每次只打印一个简单标量或长度以验证结论。代码放在标记 python 的代码块里，中文标题写在块外。用独立 text 块按顺序列出标准输出，讲解放在块外。"
KURISU_EDIT_REMINDER = "你是红莉栖，留住自然的语气和必要的原理解释，删掉替对方编的经历。按上面的 JSON 格式交正文。"


def self_contained_example(text):
    return bool(re.search(r"代码|python|程序", text, re.I) and re.search(r"示例|例子|能跑|举例", text)
                and re.search(r"输出|运行结果", text)
                and not re.search(r"联网|检索|搜索|查证|查询|帮我查|查一下|上网|请查|核实|官网|文档|来源|链接|版本|最新|当前|实时|今天|近期|发行|天气|赛果|第三方|依赖|接口|SDK|API|https?://", text, re.I))


def code_review_hint(text):
    if "浅拷贝" in text and "别名" in text and "列表" in text:
        return (KURISU_CODE_REMINDER + "这个机制要分清改外层的槽位与改内层对象本身："
                "浅拷贝不跟随外层追加或替换，但共享内层对象的修改对两边都可见。"
                "没有指定输入时可用下面已核过的样例。复制在追加之前，保持这个先后顺序。\n"
                "```python\nxs = [[0]]\nalias = xs\nother = xs.copy()\nalias.append([2])\nprint(len(other))\n"
                "xs[0][0] = 7\nprint(other[0][0])\n```\n对应两行输出为 1、7；外层追加未波及 other，内层修改两边可见。不要用整份嵌套容器或一串真假值冒充逐项核对，别加无关的第三种拷贝。")
    return KURISU_CODE_REMINDER


def quiet_company(text):
    # Only a request for quiet company. Concrete tasks, immediate danger and output contracts keep their own handling.
    if re.search(r"翻译|复述|只回|只发|原样|代码|自杀|自残|想死|不想活|救命|急救|伤害自己", text):
        return False
    company = re.search(r"陪(?:陪)?我|陪着|有人(?:陪|在)|你在就|一起(?:安静|待|坐)|跟我(?:待|坐)", text)
    quiet = re.search(r"只想|就想|就好|就行|一会|会儿|片刻|待着|别(?:教|劝|问|讲|分析|支招)|"
                      r"不用(?:教|问|说|分析|安慰)|不(?:用|想|要)(?:说|聊|讲|解释|建议|解决)|安静|静静", text)
    return bool(company and quiet)


BUSY = re.compile(r"(?:你(?:现在)?)?(?:忙吗|忙不忙|有空吗|在忙吗)[？?。！!\s]*")
SELF_INTRO = re.compile(
    r"(?:请|来|给大家|跟大家|给我|能不能|简单|做个|来个|先|[，,\s])*"
    r"(?:你?(?:自我介绍(?:一下|下)?|介绍(?:一下|下)?你?自己)|你(?:到底|究竟)?(?:是谁|叫什么(?:名字)?))"
    r"[吧呀啊呢嘛吗。！？，!?,~～\s]*"
)
TEASING = re.compile(r"(?:你|助手|红莉栖|克里斯蒂娜).{0,12}(?:嘴硬|傲娇|破防|急了|害羞|脸红|绷不住|又装|还装)"
                     r"|^(?:还|又|就|真)?(?:嘴硬|傲娇|急了|破防了)[啊呢嘛吧。！？!?~～ ]*$")
_ADDRESS = re.compile(r"(?:喂[，,！!\s]*)?(克里斯蒂娜|助手|僵尸|(?:牧濑)?红莉栖)(?:[，,。！？!?、…~～：:\s]+|$)")
def split_address(text):
    """Separate a direct QQ address for intent matching only."""
    text = text.strip()
    hit = _ADDRESS.match(text)
    return (hit[1], text[hit.end():]) if hit else ("", text)


def banter(text):
    return bool(len(text) <= 36 and TEASING.search(text) and not re.search(
        r"详细|举例|解释|为什么|原理|分析|建议|认真|翻译|复述|原样|只[回说发]|格式|代码|JSON|查|搜", text, re.I))


def private_role_reminder(settings, *, knowledge=False):
    if (settings.private_chat_persona == "kurisu"
            and not settings.private_chat_system_prompt.strip()
            and settings.private_chat_role_reminder):
        return _PRIVATE + _KNOWLEDGE if knowledge else KURISU_ROLE_REMINDER
    return ""


def group_role_reminder(settings, *, image_turn=False):
    if settings.group_chat_persona == "kurisu" and settings.group_chat_role_reminder:
        return KURISU_IMAGE_REMINDER if image_turn else KURISU_GROUP_ROLE_REMINDER
    return ""
