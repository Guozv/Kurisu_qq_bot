"""Resolve the current reply chain before reading any group image originals."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from itertools import pairwise

from packages.core.competition import CS_DOMAIN, MATCH_LANGUAGE, map_number, match_map_question
from packages.core.group_context import GroupLine

PICTURE = re.compile(
    r"图片|照片|截图|相片|原图|图像|配图|这张|那张|哪张|上[一两]张|第[一二三四1-4]张|[几一两二三四1-4]张图|"
    r"图[里中上]|(?:上面|前面|之前|刚才|引用|发|看|这|那)的?图(?!表|书|纸)|"
    r"\b(?:image|photo|screenshot|picture)\b",
    re.I,
)
VISUAL_DETAIL = re.compile(
    r"颜色|左(?:边|侧|上|下)|右(?:边|侧|上|下)|背景里|上面写|什么字|看清|放大|再仔细看"
)
CONTINUE = re.compile(
    r"(?:请|那)?(?:继续|接着|再看看|再看一眼|再说说|然后|这个|那个)"
    r"(?:说|讲|看|聊|分析|解释)?(?:刚才|前面|上面|之前|这个|那个)?(?:的?话题)?[吧啊呢。！？!? ]*"
)
OLD_REFERENCE = re.compile(
    r"(?:转发|引用)(?:署名|条目|内容|原文|记录|消息|里|中|的|说)|"
    r"(?:上面|之前|前面|刚才|上次|那条|刚刚).{0,12}(?:引用|转发)"
)


SKIP_AUTOMATIC_IMAGE = re.compile(
    r"(?:别|不要|不用|无需|不必)(?:再)?(?:看|读|分析|识别|查看|发|用|搜).{0,5}(?:图|照片|张)|(?:画|生成|搜|找)(?:一张|个|张)?图"
)


def reply_needs_image(question, anchors):
    """Prefetch only clear follow-ups. The catalogue stays available for the rest."""
    if SKIP_AUTOMATIC_IMAGE.search(question) or match_map_question(question, anchors):
        return False
    return bool(
        PICTURE.search(question) or VISUAL_DETAIL.search(question) or CONTINUE.fullmatch(question)
        or re.search(r"这(?:是|位|人|个)|那(?:是|位|人|个)|认得|认出|看得出|看出来|长得|像谁|画面|右下|左下", question)
    )


def shared_records(context):
    if not context:
        return ()
    try:
        records = json.loads(context).get("shared_message_context")
    except (ValueError, TypeError, AttributeError):
        return ()
    return tuple(r for r in records[:8] if isinstance(r, dict)) if isinstance(records, list) else ()


def has_image(message):
    return bool(message.get("image_ids") or "[本轮附有" in str(message.get("content", "")))


@dataclass(frozen=True, repr=False)
class GroupFocus:
    anchors: tuple[str, ...]
    parent_id: str
    pictures: tuple[dict, ...]
    archive: GroupLine | None
    explicit: bool
    bot_reply: tuple[str, ...] = ()
    resolved: bool = False
    linked_id: str = ""


def receipt_parent(history, mid):
    """Resolve media only with a delivery receipt, never a guessed caption match."""
    if not mid:
        return None
    parents = [
        m for m, answer in pairwise(history)
        if m.get("role") == "user" and answer.get("role") == "assistant"
        and (mid == str(answer.get("message_id") or "") or mid in map(str, answer.get("message_ids", ())))
    ]
    return parents[0] if len(parents) == 1 else None


def _answer_parent(history, mid, quoted):
    """A quoted bot caption can be truncated, duplicated or absent in saved history."""
    matches = []
    for previous, answer in pairwise(history):
        if previous.get("role") != "user" or answer.get("role") != "assistant":
            continue
        if mid and (str(answer.get("message_id")) == mid or mid in answer.get("message_ids", ())):
            return previous
        body = str(answer.get("content", "")).strip()
        if (
            isinstance(quoted, str)
            and quoted
            and (body == quoted or len(quoted) >= 160 and body.startswith(quoted))
        ):
            matches.append(previous)
    return matches[0] if len(matches) == 1 else None


def _related_question(recent, target):
    """Recover a missing reply edge only for a shared, unambiguous subject."""

    def names(text):
        return {
            t for t in _topics(text) if t.isascii() and not (CS_DOMAIN.search(t) or MATCH_LANGUAGE.search(t))
        }

    subjects = names(target["text"])
    preceding = recent[: recent.index(target)]
    related = [
        row
        for row in preceding[-5:]
        if row.get("role") == "user"
        and row.get("text")
        and "[图片]" not in row["text"]
        and subjects & names(row["text"])
    ]
    return str(related[0].get("message_id") or "") if len(related) == 1 else ""


def _quoted_turn(history, users, recent, mid, attachment, bot_id):
    """Prefer a resolved quote and its actual parent to the last ambient speaker."""
    records = shared_records(attachment)
    quotes = [r["text"] for r in records if r.get("source") == "quote" and isinstance(r.get("text"), str)]
    target = next((r for r in recent if mid and str(r.get("message_id")) == mid), None)
    if target and target.get("text"):
        if not quotes or not target["text"].startswith(quotes[0]):
            quotes.append(target["text"])
        else:
            quotes[0] = target["text"]
    if not quotes:
        quotes = [r["text"] for r in records if isinstance(r.get("text"), str)]
    parent = str(target.get("reply_to_message_id") or "") if target else ""
    bot_quote = next(
        (r.get("text") for r in records if r.get("source") == "quote" and r.get("speaker_id") == bot_id),
        "",
    )
    if target:
        bot_quote = target.get("text", "") if target.get("speaker_id") == bot_id else ""
    bot_quote = bot_quote.strip() if isinstance(bot_quote, str) else ""
    # Only an actual reply edge or a uniquely matched saved answer may identify
    # a parent for a public lookup. A topic-overlap guess is for display only.
    reply_to = parent
    # QQ supplies the bot's outgoing message ID only on the transport side.
    # If available, follow its reply edge back to the stored user turn.
    linked = next(((m, r) for m, r in reversed(users) if r.mid and r.mid in (mid, parent)), None)
    if not linked and not parent:
        original = _answer_parent(history, mid, bot_quote)
        if original:
            linked = original, GroupLine.stored_user(original)
            parent = linked[1].mid
        elif target and target.get("role") == "assistant" and target.get("text"):
            # This only prioritizes text. An inferred link never restores media.
            parent = _related_question(recent, target)
    if parent:
        original = next((r for r in recent if str(r.get("message_id")) == parent), None)
        if original and original.get("text"):
            quotes.append(original["text"])
    if linked:
        quotes.append(linked[1].text)
    if not quotes and attachment and not attachment.lstrip().startswith(("{", "[")):
        quotes.append(attachment[:500])
    bot_reply = ()
    if bot_quote:
        prompt = linked[1].text if linked else next(
            (r["text"] for r in recent if reply_to and str(r.get("message_id")) == reply_to
             and r.get("role") == "user" and r.get("text")), "")
        bot_reply = (prompt, bot_quote)
    return tuple(dict.fromkeys(q for q in quotes if q)), parent, linked, bot_reply, bool(target or parent or linked)


def _topics(text):
    """Ignore reference words when matching a subject in an old caption."""
    text = re.sub(
        r"看看|刚才|之前|上面|前面|引用|转发|那条|一下|什么|内容|发的|里面|一个|这个|那个|评价|解释|如何",
        " ",
        PICTURE.sub(" ", text.split("\n[本轮附有", 1)[0][:500]),
    )
    return set(re.findall(r"[a-z][a-z0-9]{2,}", text.casefold())) | set(
        re.findall(r"(?=([\u3400-\u9fff]{2}))", text)
    )


def _best_match(candidates, question):
    words = _topics(question)

    def score(item):
        row = item[1]
        subjects = _topics(row.text)
        for ref in row.references:
            subjects.update(_topics(str(ref.get("text") or "")))
        return len(subjects & words)

    return max(reversed(candidates), key=score, default=None)


def _picture_turns(users, recent, question, linked, anchors, *, mid, explicit, current_images, user_id,
                   verified_bot_reply=False):
    compare = re.search(r"比较|对比|两张|几张|这些图|那些图", question)
    if SKIP_AUTOMATIC_IMAGE.search(question):
        return []
    if current_images and not (compare and re.search(r"之前|上面|前面|刚才|上一张|上次", question)):
        return []
    visual = PICTURE.search(question)
    number = map_number(question)
    if linked and mid and linked[1].mid == mid and has_image(linked[0]):
        return [linked]
    if (verified_bot_reply and linked and len(linked[0].get("image_ids", ())) == 1
            and reply_needs_image(question, anchors)):
        return [linked]
    if match_map_question(question, anchors):
        return []
    if linked and has_image(linked[0]):
        return (
            [linked]
            if visual or number or VISUAL_DETAIL.search(question) or CONTINUE.fullmatch(question)
            else []
        )
    if explicit and (not any(PICTURE.search(q) for q in anchors) or any("[图片]" in q for q in anchors)):
        return []  # An unrelated or unresolved reply never selects the last photo.
    if not explicit and users and has_image(users[-1][0]):
        # Short continuations and shared subject names need not mention 图片 again.
        previous = users[-1][1]
        immediate = not recent or any(
            r.get("role") == "user"
            and (str(r.get("message_id")) == previous.mid or "[图片]" in r.get("text", ""))
            for r in recent[-2:]
        )
        shared = _topics(question) & _topics(previous.text)
        # A generic Chinese verb shared by two questions is not an image reference.
        specific = any(t.isascii() for t in shared) or (
            shared and re.search(r"这个|那个|呢[？?。]?$", question)
        )
        visual = visual or (
            immediate and (CONTINUE.fullmatch(question) or VISUAL_DETAIL.search(question) or specific)
        )
    if not (visual or number):
        return []
    candidates = [(m, r) for m, r in users if has_image(m)]
    if re.search(r"我(?:刚才|之前|刚刚)?发的|我的(?:图片|照片|截图)", question):
        candidates = [(m, r) for m, r in candidates if r.speaker == user_id]
    named = [(m, r) for m, r in candidates if r.name and r.name in question]
    candidates = named or candidates
    if compare:
        return candidates[-4:]
    best = _best_match(candidates, question)
    if not best:
        return []
    selected = [best]
    if number and not compare and len(best[0].get("image_ids", ())) >= number and not best[1].references:
        # Keep a stable index for a single requested original, including archived turns.
        item = dict(best[0], image_ids=[best[0]["image_ids"][number - 1]])
        if len(best[0].get("image_sources", ())) >= number:
            item["image_sources"] = [best[0]["image_sources"][number - 1]]
        return [(item, best[1])]
    if number and len(best[0].get("image_ids", ())) < number:
        # A sequence can be sent in several consecutive messages.
        for item in reversed(users[: users.index(best)]):
            if item not in candidates or item[1].speaker != best[1].speaker:
                break
            selected.insert(0, item)
            if sum(len(m.get("image_ids", ())) for m, _ in selected) >= number:
                break
        if not visual and number > sum(len(m.get("image_ids", ())) for m, _ in selected):
            return []  # No original corresponds to the requested ordinal.
    return selected


def group_focus(history, recent, question, reply_id, attachment, *, current_images, user_id, bot_id,
                active_history=None):
    mid = str(reply_id) if reply_id is not None else ""
    explicit = bool(mid or attachment)
    users = [(m, GroupLine.stored_user(m)) for m in history if m.get("role") == "user"]
    parent, linked, bot_reply, resolved = "", None, (), False
    if explicit:
        anchors, parent, linked, bot_reply, resolved = _quoted_turn(history, users, recent, mid, attachment, bot_id)
    else:
        # A public lookup that follows an implicit "what about that?" belongs
        # to the sender. The labelled room excerpt is separately available.
        anchors = tuple(r["text"] for r in reversed(recent) if r.get("role") == "user"
                        and r.get("speaker_id") == user_id and r.get("text"))[:5]
        if not anchors:
            # The complete archive remains available for an explicitly requested picture.
            active = history if active_history is None else active_history
            last = next((m for m in reversed(active) if m.get("role") == "user"
                         and GroupLine.stored_user(m).speaker == user_id), None)
            if last:
                anchors = (GroupLine.stored_user(last).text,)
            elif recent:
                # A newcomer may ask about the room's public discussion.
                anchors = tuple(r["text"] for r in reversed(recent[-5:])
                                if r.get("role") == "user" and r.get("text"))
    selected = _picture_turns(
        users,
        recent,
        question,
        linked,
        anchors,
        mid=mid,
        explicit=explicit,
        current_images=current_images,
        user_id=user_id,
        verified_bot_reply=bool(linked and mid and (
            receipt_parent(history, mid) is linked[0] or any(
                str(r.get("message_id")) == mid and r.get("speaker_id") == bot_id
                and str(r.get("reply_to_message_id") or "") == linked[1].mid and linked[1].mid
                for r in recent
            )
        )),
    )
    archive = None
    if linked and mid and linked[1].mid == mid and not current_images:
        archive = linked[1]
    elif not explicit and OLD_REFERENCE.search(question):
        source = "forward" if "转发" in question else "quote"
        candidates = [(m, r) for m, r in users if any(ref.get("source") == source for ref in r.references)]
        if best := _best_match(candidates, question):
            archive = best[1]
    if selected and not attachment:
        archive = selected[-1][1]
    linked_id = linked[1].mid if linked and linked[1].speaker == user_id and mid else ""
    return GroupFocus(anchors, parent, tuple(m for m, _ in selected), archive, explicit, bot_reply, resolved, linked_id)
