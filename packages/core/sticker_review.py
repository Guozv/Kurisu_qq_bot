"""Decide whether an image can be shared as an automatic chat reaction.

Use evidence about the actual image, never suggested use cases or mood.
The same checks apply to saved descriptions produced before image_kind.
"""

from __future__ import annotations

import re
import unicodedata

REACTIONS = frozenset({"sticker", "meme"})
IMAGE_KINDS = REACTIONS | {"screenshot", "photo", "artwork", "document", "other", "uncertain"}

_SCREEN = re.compile(
    r"截图|截屏|屏幕快照|屏摄|拍屏|录屏|聊天记录|聊天窗口|聊天界面|消息列表|"
    r"(?:软件|手机|电脑|应用|程序|系统|游戏|网页|操作|用户|登录|支付|工具|产品|查询|后台|管理|搜索|app|ui)"
    r"(?:的)?(?:画面|页面|面板|屏幕|界面|窗口)|"
    r"仪表盘|控制台|监控面板|额度面板|数据面板|用量面板|状态栏|菜单栏|导航栏|进度条|输入框|地址栏|搜索框|"
    r"代码片段|报错信息|终端输出|命令行窗口|成绩查询|重修申请|成绩单|课程表|二维码|"
    r"数据报表|统计图表|支付凭证|订单详情|聊天气泡|聊天对话框|新闻卡片|海报|通知公告|付款码|条形码|壁纸|证件图|代码编辑器|"
    r"(?:界面|窗口|页面|面板).{0,80}(?:按钮|图标|文字|列表|弹窗)|"
    r"(?:按钮|图标|弹窗).{0,80}(?:界面|窗口|页面|面板)|\bscreenshot\b",
    re.I,
)
_PHOTO = re.compile(
    r"自拍|合影|人像照|证件照|生活照|随手拍|抓拍|实拍|真实照片|真人照片|人物照片|"
    r"风景照|旅游照|写真照|相片|照片|手机拍摄|实景拍摄|纪念照|日常照|生活随拍|旅游风景|风景图|\b(?:selfie|photograph|photo)\b", re.I
)
_INFORMATION = re.compile(
    r"(?:今日|每周|本周|本月|剩余|可用|每日|小时)(?:使用)?(?:限额|额度|用量)|"
    r"(?:额度|用量|限额)(?:已|即将|还)?(?:剩余|用尽|耗尽|不足|重置|恢复|上限|已满)|"
    r"搜索结果共|验证码|准考证|身份证|银行卡|收款码|登录密码|"
    r"[\w.+-]+@[\w.-]+\.[a-z]{2,}|(?<!\d)1[3-9]\d{9}(?!\d)|https?://", re.I
)
_UNCERTAIN = re.compile(
    r"(?:不确定|无法判断|难以判断|不清楚|不能确定|无法确认).{0,8}?(?:是不是|是否|算不算|能否)(?:为|是|算是|属于|作为|可用作|用作|一张|聊天|真正的){0,3}"
    r"(?:表情包|反应图|梗图|贴纸)|(?:并非|不是|不像|不能作为|不适合(?:用作|当作|作为)?)(?:聊天|一张|明确的|典型的){0,2}(?:表情包|反应图|梗图|贴纸)|"
    r"可能是(?:普通|日常|真人|生活|聊天|界面)(?:照|图|截图)"
)
# Do not interpret a generic "表情平静" in a portrait as a reaction.
_CHARACTER = re.compile(r"卡通|动漫|动画|二次元|漫画|简笔|手绘|插画|拟人|[Qq]版|像素|黄脸|黄豆|团子|人偶|小人|小生物|角色|猫|狗|犬|仓鼠|企鹅|兔|熊|小动物|动物|表情符号")
_EXPRESSION = re.compile(
    r"大笑|笑哭|微笑|苦笑|冷笑|偷笑|捂嘴|捂脸|捂眼|咧嘴|抿嘴|流泪|眼泪|泪水|泪汪|哭|委屈|"
    r"害羞|脸红|红晕|疑惑|困惑|问号|震惊|惊讶|吃惊|惊恐|惊吓|瞪|呆滞|惊呆|愤怒|生气|"
    r"无语|无奈|嫌弃|撇嘴|眯眼|斜眼|白眼|叹气|汗颜|鼓掌|点赞|比心|挥手|摇头|点头|举手|抱抱|欢呼|得意|"
    r"冒汗|托腮|挥拳|鼓脸|皱眉|红脸|半睁眼|比耶|敬礼|冒火|泪眼|冒爱心|倒拇指|夸张反应|举牌|翻滚"
)
_MEME = re.compile(r"表情包|表情符号|梗图|反应图|表情贴纸|颜文字|熊猫头|蘑菇头|[笑哭脸泪怒疑惊呆汗喜双]表情|[问叹]号表情|emoji", re.I)
_PERSON = re.compile(r"真人|男子|男性|男生|男人|女子|女性|女生|女人|小孩|儿童|婴儿|年轻人|老年人|中年人")


def review_reason(description: dict) -> str:
    """Return a short, non-sensitive explanation, or an empty string if approved."""
    kind = description.get("image_kind")
    if "image_kind" in description and (not isinstance(kind, str) or kind not in REACTIONS):
        if kind == "screenshot":
            return "疑似屏幕截图或信息展示图"
        if kind == "photo":
            return "疑似照片或自拍"
        return "图片类型未通过表情审核"
    title, visual, caption, uncertainty = (
        unicodedata.normalize("NFKC", str(description.get(key) or "")).strip()
        for key in ("title", "visual", "visible_text", "uncertainty")
    )
    if not title or not visual:
        return "缺少可核对的画面说明"
    scene = title + "\n" + visual
    if _SCREEN.search(scene):
        return "疑似屏幕截图或信息展示图"
    if _PHOTO.search(scene):
        return "疑似照片或自拍"
    if _INFORMATION.search(scene + "\n" + caption) or len(re.sub(r"\s+", "", caption)) > 64:
        return "含信息面板、联系方式或大段文字"
    if description.get("usable") is not True:
        return "视觉审核未批准自动配图"
    if _UNCERTAIN.search(uncertainty) or _UNCERTAIN.search(scene):
        return "无法确认是表情或反应图"
    drawn = _CHARACTER.search(scene)
    if _PERSON.search(scene) and not drawn and not _MEME.search(scene):
        return "疑似普通人物照"
    short_caption = 1 <= len(caption) <= 16 and caption not in {"[看不清]", "无", "无文字"}
    if kind in REACTIONS or _MEME.search(scene) or (drawn and (_EXPRESSION.search(scene) or short_caption)):
        return ""
    return "旧说明缺少明确的表情或反应特征"
