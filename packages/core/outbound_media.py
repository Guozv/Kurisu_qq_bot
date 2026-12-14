"""Bounded image bytes and typed QQ replies. Never send an arbitrary file or URL."""
from __future__ import annotations

import base64
import io
import re
from dataclasses import dataclass, field

from nonebot.adapters.onebot.v11 import Message, MessageSegment

from packages.core.media import MediaUnavailable

MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_PIXELS = 16_000_000
MAX_ANIMATED_PIXELS = 36_000_000
MAX_FRAMES = 120
TEXT_PART_SIZE = 3500


@dataclass(frozen=True)
class InlineFace:
    offset: int
    face_id: int


# Verified against the live NeroNet 2.2.2 fetch_sys_faces catalog. These are
# small system faces, distinct from learned images or an account's favorites.
QQ_FACES = {"微笑": 14, "呲牙": 13, "偷笑": 20, "捂脸": 264, "白眼": 22, "流汗": 27,
            "惊讶": 0, "流泪": 5, "发怒": 11, "赞": 76, "狗头": 277, "疑问": 32}
_QQ_FACE_IDS = frozenset(QQ_FACES.values())


@dataclass(frozen=True)
class StickerHint:
    text: str
    mood: str | None = None
    position: str = "after"
    inline: tuple[InlineFace, ...] = ()


_HSPACE = r"[^\S\r\n]"
_NAME = rf"(?:qq(?:{_HSPACE}*表情)?|表情包?)"
# Reserve these bracket-prefixed spellings even when broken, but never parse
# untrusted text as CQ. Unterminated reserved tags end at a bracket/newline.
_CONTROL = re.compile(
    rf"(?:[\[［]{{2,}}{_HSPACE}*{_NAME}(?={_HSPACE}|[:：\]］\u3400-\u9fff]|$)"
    rf"|[\[［]{_HSPACE}*{_NAME}(?={_HSPACE}*[:：])"
    rf"|[\[［]{_HSPACE}*CQ{_HSPACE}*[:：]{_HSPACE}*face(?=[,\]］]|$))"
    r"[^\[\]［］\r\n]*(?:[\]］]+|(?=[\[［\r\n]|$))",
    re.I,
)
_FACE_TAG = re.compile(r"\[\[qq[:：]([^\[\]\r\n]{1,12})\]\]", re.I)
_ASSET_TAG = re.compile(r"\[\[表情(?:包)?[:：](?:(前|后)[:：])?([^\[\]\r\n:：]{1,24})\]\]")
_NO_STICKER = re.compile(
    r"https?://|www\.|[\x60]|(?:^|\n)[^\S\r\n]*(?:[#＃](?:[A-Za-z_]+|帮助|状态|清空记忆|表情|黑名单|搜图|读链接|校园跑)(?=\s|$)|\$|/[^ /\n]+/|sudo[ \t]|(?:curl|wget|chmod|systemctl)[ \t])|"
    r"原理|教程|步骤|代码|编程|编译|接口|命令|配置|部署|服务器|故障|"
    r"排查|报错|日志|异常|漏洞|蓝屏|宕机|修复|算法|数据库|论文|数学|公式|翻译|总结|输出|返回|原样|"
    r"讲解|解释|用法|运行结果|代码块|伪代码|"
    r"查一下|搜索|联网|新闻|比分|赛程|赔率|起飞时间|天气预报|首都|实时价格|"
    r"(?:别|不要|不准|不许|不用|不加|不发|无需)(?:给我)?(?:发|加|用|带)?(?:任何|小|QQ)?表情|严肃|紧急|危机|病历|病情|诊断|抑郁|生病|病了|发烧|处方|自杀|自残|轻生|想死|不想活|伤害自己|结束生命|跳楼|割腕|"
    r"去世|死亡|葬礼|受伤|事故|车祸|灾难|求救|救命|急救|住院|用药|药量|手术|胸痛|呼吸困难|"
    r"法律|律师|诉讼|起诉|报警|失业|债务|财务|投资|理财|贷款|股票|合规|"
    r"(?<![a-z0-9_])(?:api|sql|json|xml|yaml|python|javascript|docker|k8s|"
    r"http|ssh|git|sdk|npm|linux|ddl|bug|traceback|exception)(?![a-z0-9_])", re.I,
)
_STRUCTURED = re.compile(r"(?:^|\n)\s*(?:[\[{>]|#{1,6}(?=\s|$)|[-*+]\s|\d+[、)](?:\s*)|\d+\.(?!\d))")
# A bare machine-like identifier is not a chat sentence. Keep such inputs
# verbatim on the web bridge instead of appending conversational instructions.
_OPAQUE_TOKEN = re.compile(r"[A-Za-z0-9]+(?:[._:@=-][A-Za-z0-9]+)+")


def _hard_sticker_block(text: str) -> bool:
    return bool(_STRUCTURED.search(text) or _NO_STICKER.search(text) or _CONTROL.search(text)
                or _OPAQUE_TOKEN.fullmatch(text.strip()))


def _sticker_text_ok(text: str, limit: int) -> bool:
    if not isinstance(text, str):
        return False
    body = text.strip()
    return (0 < len(body) <= limit and len(body.splitlines()) <= 3 and any(c.isalnum() for c in body)
            and not _hard_sticker_block(body))


def sticker_chat_ok(text: str) -> bool:
    """Ordinary chat is eligible unless it looks formal, technical or unsafe."""
    return _sticker_text_ok(text, 200)


def sticker_quote_ok(text: str) -> bool:
    """A resolved quote is context, so don't apply the new-message length cap."""
    return isinstance(text, str) and bool(text.strip()) and not _hard_sticker_block(text)


def sticker_answer_ok(text: str) -> bool:
    """Apply the same exclusions to the clean, short visible reply."""
    return _sticker_text_ok(text, 160)


def sticker_prompt(labels: tuple[str, ...], *, inline=False, text="", compact=False) -> str:
    goodnight = bool(re.search(r"(?:^|[，,。！!\s])晚安(?:[呀啦啊~～，,。！!\s]|$)|我先(?:去)?睡.{0,8}明天", text))
    milestone = bool(re.search(r"终于|总算|盼了.{0,5}(?:好久|很久)|(?:织完|拼完|做完|跑完).{0,5}第一|拼上啦|成功啦|得奖", text))
    loud = bool(re.search(r"哈{3,}|[！!]{2,}|笑翻|笑出声", text))
    teased = bool(re.search(r"嘴硬|可爱|纠正名字|夸我|猜中|秒懂|看穿|偷偷|穿反|闹笑话|手滑|弄反|你笑我|把.{1,12}当(?:成|作)", text))
    loud = loud or (len(text.strip()) >= 16 and text.rstrip().endswith(("！", "!")) and not (goodnight or teased))
    if compact and (inline or labels) and not (loud or teased or goodnight or milestone):
        forms = ["内联 [[qq:名称]]"] if inline else []
        if labels:
            forms.append("独立一行 [[表情包:前:标签]] 或 [[表情包:后:标签]]，标签可选" + "、".join(labels))
        return "默认纯文字。情绪贴切时最多选一种，" + " 或 ".join(forms) + "。"
    lines = ["普通 QQ 对话默认发纯文字。普通打招呼、提问、关心、推荐和随口说件事，直接回话就够了。只有下述情绪贴切才加一种。"]
    if inline:
        if loud:
            lines.append("内联 [[qq:名称]] 是给小尴尬、轻反问的。这一次对方在讲整拍的热闹事，别拿内联脸替代图片，轻轻笑就直接用文字。名称表：" + "、".join(QQ_FACES) + "。")
        elif not (teased or goodnight or milestone):
            lines.append("这句用文字就很自然，平常接话不用配脸。内联格式 [[qq:名称]] 留给明显被戳穿的小尴尬。")
        else:
            lines.append("被打趣、嘴硬找补、被看穿的小尴尬，或想递个白眼的轻微吐槽，用一个内联脸补语气，"
                         "如 [[qq:白眼]] 或 [[qq:疑问]]。自然放在那句里，可选：" + "、".join(QQ_FACES) + "。")
    if labels:
        before_moods = ("吐槽", "惊讶", "无奈") if loud and not milestone else ("惊讶", "吐槽", "困惑")
        before = next((m for m in before_moods if m in labels), labels[0])
        after_moods = ("开心", "得意", "赞同") if (milestone or loud) and not goodnight else ("晚安", "开心", "赞同")
        after = next((m for m in after_moods if m in labels), labels[-1])
        lines.append(f"很离谱让人笑出声、真正想庆祝、专门道晚安，才配一张独立的反应图。先甩图时首行 [[表情包:前:标签]]，"
                     f"例如 [[表情包:前:{before}]]；说完补图时末行 [[表情包:后:{after}]]。图签：" + "、".join(labels) + "。")
        if goodnight and "晚安" in labels:
            lines.append("这是专程道晚安，恰好有专用图，想认真回应就把 [[表情包:后:晚安]] 单独放在道别之后。")
        elif milestone and "开心" in labels:
            lines.append("对方特意来报喜，真替他高兴时，正文后面补一张 [[表情包:后:开心]] 很合适；轻轻说句话也可以。")
        elif loud:
            lines.append(f"这句可以先甩个反应图接梗，选图时首行写 [[表情包:前:{before}]]，再说你的吐槽。要是文字就能接住，这一轮就纯文字。")
    if inline and teased and not (loud or milestone or goodnight):
        lines.append("这句带着打趣。被当面说中而嘴硬时，可以用一个小脸补那点尴尬；话里已经带笑就用文字。不上大图。")
    return "\n".join(lines) + "\n两个标记不叠，正文照常写。严肃、技术、事实或指定格式全用纯文字。"


def strip_reply_controls(text: str) -> str:
    return parse_chat_reply(text).text


def parse_chat_reply(answer: str, labels: tuple[str, ...] = (), *, inline=False) -> StickerHint:
    """Return plain history text and validated, non-executable decoration metadata."""
    matches = list(_CONTROL.finditer(answer))
    if not matches:
        return StickerHint(answer)
    tail_start = answer.rfind("\n", 0, len(answer.rstrip())) + 1
    marker = None
    assets = [m for m in matches if re.match(r"[\\[［]+[^\\S\\r\\n]*表情", m[0])]
    if len(assets) == 1:
        asset = assets[0]
        parsed = _ASSET_TAG.fullmatch(asset[0])
        if parsed:
            # The old protocol keeps its standalone terminal line. New
            # positioned markers additionally tolerate models putting 前 at
            # the beginning and 后 immediately after the last sentence.
            final_line = bool(_ASSET_TAG.fullmatch(answer[tail_start:].strip()))
            at_edge = (asset[0].startswith("[[表情包") and (
                parsed[1] == "前" and not answer[:asset.start()].strip()
                or parsed[1] == "后" and not answer[asset.end():].strip()))
            if final_line or at_edge:
                marker = parsed
    mood = marker[2].strip() if marker else None
    position = "before" if marker and marker[1] == "前" else "after"
    body_lines, faces = [], []
    length = 0
    for line in answer.splitlines(keepends=True):
        pieces, line_faces, cursor, offset = [], [], 0, 0
        found = list(_CONTROL.finditer(line.rstrip("\r\n")))
        for match in found:
            chunk = line[cursor:match.start()]
            pieces.append(chunk)
            offset += len(chunk)
            valid = _FACE_TAG.fullmatch(match[0]) if inline else None
            if valid and (face_id := QQ_FACES.get(valid[1].strip())) is not None:
                line_faces.append(InlineFace(length + offset, face_id))
            cursor = match.end()
        pieces.append(line[cursor:])
        cleaned = "".join(pieces)
        if found and not cleaned.strip():
            continue  # No blank line for a control-only line.
        body_lines.append(cleaned)
        faces.extend(line_faces)
        length += len(cleaned)
    raw_body = "".join(body_lines)
    body = raw_body.strip()
    left = len(raw_body) - len(raw_body.lstrip())
    allowed = sticker_answer_ok(body)
    faces = tuple(InlineFace(min(max(face.offset-left, 0), len(body)), face.face_id) for face in faces[:1]) if allowed else ()
    return StickerHint(body, mood if allowed and mood in labels else None, position, faces)


def extract_sticker_hint(answer: str, labels: tuple[str, ...]) -> tuple[str, str | None]:
    result = parse_chat_reply(answer, labels)
    return result.text, result.mood


@dataclass(frozen=True)
class MediaReply:
    text: str = ""
    image: bytes | None = field(default=None, repr=False)
    sticker: bool = False
    face_id: int | None = None
    position: str = "after"
    inline: tuple[InlineFace, ...] = ()
    rejected_text: str = ""

    def __post_init__(self):
        if not isinstance(self.text, str):
            raise TypeError("Reply text must be a string")
        if self.image is not None and (type(self.image) is not bytes or not 0 < len(self.image) <= MAX_IMAGE_BYTES):
            raise ValueError("Invalid reply image bytes")
        if self.face_id is not None and (type(self.face_id) is not int or not 0 <= self.face_id <= 4096 or self.image is not None):
            raise ValueError("Invalid QQ face ID")
        if self.position not in {"before", "after"} or self.position == "before" and not (self.sticker and self.image):
            raise ValueError("Invalid sticker position")
        if (len(self.inline) > 1 or any(not isinstance(item, InlineFace) or item.face_id not in _QQ_FACE_IDS
                or type(item.face_id) is not int or type(item.offset) is not int or not 0 <= item.offset <= len(self.text)
                for item in self.inline) or self.inline and (not self.text or self.face_id is not None)):
            raise ValueError("Invalid inline QQ face")
        if not self.text and self.image is None and self.face_id is None:
            raise ValueError("Empty media reply")


def normalize_image(data: bytes, *, animated: bool = False) -> bytes:
    """Inspect actual image data and re-encode it with bounded dimensions and frames."""
    from PIL import Image, ImageOps

    error = "这张图片格式、大小或帧数不受支持。"
    if type(data) is not bytes or not 0 < len(data) <= MAX_IMAGE_BYTES:
        raise MediaUnavailable(error)
    try:
        with Image.open(io.BytesIO(data), formats=("PNG", "JPEG", "GIF", "WEBP")) as source:
            width, height = source.size
            if not 0 < width * height <= MAX_PIXELS:
                raise MediaUnavailable(error)
            frames = getattr(source, "n_frames", 1) if animated else 1
            if not 1 <= frames <= MAX_FRAMES or (frames > 1 and frames * width * height > MAX_ANIMATED_PIXELS):
                raise MediaUnavailable(error)
            output = io.BytesIO()
            if frames > 1:
                rendered, durations = [], []
                for index in range(frames):
                    source.seek(index)
                    frame = source.convert("RGBA")
                    frame.thumbnail((512, 512), Image.Resampling.LANCZOS)
                    frame.info.clear()
                    rendered.append(frame)
                    try:
                        durations.append(max(20, min(5000, int(source.info.get("duration", 100)))))
                    except (ValueError, OverflowError, TypeError):
                        durations.append(100)
                rendered[0].save(output, format="GIF", save_all=True, append_images=rendered[1:],
                                 duration=durations, loop=0, disposal=2)
            else:
                frame = ImageOps.exif_transpose(source)
                # JPEG is compact for photographs. Keep alpha where it actually exists.
                alpha = frame.mode in {"RGBA", "LA"} or "transparency" in frame.info
                if alpha:
                    frame = frame.convert("RGBA")
                    if frame.getchannel("A").getextrema() == (255, 255):
                        alpha = False
                frame = frame.convert("RGBA" if alpha else "RGB")
                frame.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
                frame.info.clear()
                frame.save(output, format="PNG" if alpha else "JPEG", quality=87)
            result = output.getvalue()
    except MediaUnavailable:
        raise
    except (OSError, ValueError, TypeError, OverflowError, EOFError, SyntaxError, Image.DecompressionBombError):
        raise MediaUnavailable(error) from None
    if not 0 < len(result) <= MAX_IMAGE_BYTES:
        raise MediaUnavailable(error)
    return result


@dataclass
class OutboundPart:
    message: Message
    media: bool = False
    optional: bool = False
    body: bool = True


def rejected_image_fallback(answer, part, error):
    """Only a definitive OneBot rejection can authorize a second, text-only send."""
    from nonebot.adapters.onebot.v11.exception import ActionFailed
    if (isinstance(error, ActionFailed) and error.info.get("status") == "failed"
            and type(error.info.get("retcode")) is int and error.info["retcode"] != 0 and part.media
            and isinstance(answer, MediaReply) and answer.rejected_text):
        return outbound_plan(answer.rejected_text)
    return []


def outbound_plan(reply: str | MediaReply) -> list[OutboundPart]:
    """Split optional sticker images from their protected textual reply."""
    text = reply.text if isinstance(reply, MediaReply) else reply
    if not isinstance(text, str):
        raise TypeError("Unsupported QQ reply")
    # A last-mile guard for plain-text paths. Never use Message(text) here,
    # since that would let an untrusted CQ string introduce message segments.
    if _CONTROL.search(text):
        text = strip_reply_controls(text)
        inline = ()
    else:
        inline = reply.inline if isinstance(reply, MediaReply) else ()
    parts = []
    for start in range(0, len(text), TEXT_PART_SIZE):
        end = min(start + TEXT_PART_SIZE, len(text))
        message = Message()
        cursor = start
        for face in inline:
            if start <= face.offset < end or face.offset == end == len(text):
                if cursor < face.offset:
                    message.append(MessageSegment.text(text[cursor:face.offset]))
                # NeroNet's explicit small mode prevents a real super-face
                # (e.g. 流泪) from being rendered as an animated sticker.
                message.append(MessageSegment("face", {"id": str(face.face_id), "large": "0"}))
                cursor = face.offset
        if cursor < end:
            message.append(MessageSegment.text(text[cursor:end]))
        parts.append(OutboundPart(message))
    if not isinstance(reply, MediaReply):
        return parts
    media = None
    if reply.image is not None:
        data = {"file": "base64://" + base64.b64encode(reply.image).decode("ascii"), "sub_type": 1 if reply.sticker else 0}
        media = MessageSegment("image", data)
    elif reply.face_id is not None:
        media = MessageSegment.face(reply.face_id)
    if media and parts and not reply.sticker:
        parts[-1].message.append(media)
        parts[-1].media = True
    elif media:
        separate = OutboundPart(Message(media), media=True, optional=bool(parts and reply.sticker and reply.image), body=False)
        if reply.position == "before":
            parts.insert(0, separate)
        else:
            parts.append(separate)
    return parts


def outbound_messages(reply: str | MediaReply) -> list[tuple[Message, bool]]:
    return [(part.message, part.media) for part in outbound_plan(reply)]
