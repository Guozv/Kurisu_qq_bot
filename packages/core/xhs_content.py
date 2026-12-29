"""Read one public note. Never serialize page state, account data or media URLs."""

import asyncio
import base64
import io
import json
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl

from bs4 import BeautifulSoup
from PIL import Image, ImageOps

from packages.core import xhs_url
from packages.core.link_reader import MAX_BODY_BYTES, REDIRECT_CODES, _compact_text

_MAX_IMAGES = 4
_MAX_JPEG = 3 * 1024 * 1024 * 3 // (4 * _MAX_IMAGES)
_MAX_COMMENTS = 20
_MAX_REPLIES = 10
_CDN = re.compile(r"https://sns-(?:webpic|img)(?:-(?:qc|hw|bd|qn))?\.xhscdn\.com/[a-zA-Z0-9_./~!+-]+")
_RESTRICTED = re.compile(
    r"仅(?:自己|本人|我|好友|朋友|粉丝|关注者|互关|互相关注|部分人|指定用户|会员|作者).{0,16}?可见|"
    r"私密笔记|非公开笔记|无权查看|没有权限|权限不足|笔记(?:已被删除|已删除|已下架|不存在)|"
    r"付费(?:可见|阅读|查看|内容|解锁|笔记)|(?:购买|订阅|付费|开通会员)后(?:方可|才能|可)?(?:查看|阅读|浏览|解锁)|"
    r"private (?:post|note)|friends only|only me|paywall|subscribers only",
    re.I,
)
_CHALLENGE = re.compile(
    r"安全验证|安全校验|请完成验证|验证码验证|滑动验证|滑块|风险验证|访问异常|验证身份|二次验证|操作频繁|"
    r"访问频繁|网络环境存在风险|风控|captcha|security verification|security check|verify your identity|unusual activity",
    re.I,
)
_LOGIN = re.compile(
    r"登录(?:后|即可|才能|以)(?:查看|阅读|继续|浏览)|请先登录|登录已失效|扫码登录|log in to (?:view|continue)",
    re.I,
)
_GATE = re.compile(f"{_LOGIN.pattern}|{_CHALLENGE.pattern}", re.I)
_SENSITIVE = re.compile(
    r"(?:xsec[_-]?(?:token|source)|(?:access[_-]?)?token|session(?:id)?|cookie|authorization|"
    r"api[_-]?key|password|secret|验证码|手机号|手机号码|密码|小红书号|登录账号)\s*[:：=]|"
    r"(?:https?://|www\.|(?:xiaohongshu|xhslink|rednote|xhscdn)\.com/)",
    re.I,
)
_IDENTIFIER = re.compile(
    r"[a-z0-9.+_-]@[a-z0-9.-]+\.[a-z]{2,}|\b(?:sk-|gh[pousr]_|github_pat_|xox[baprs]-)[\w-]{12,}|"
    r"\beyJ[\w-]{5,}\.[\w-]+\.[\w-]+|\bBearer\s+[a-z0-9._-]+|"
    r"(?:微信号?|手机号|电话|QQ号?|小红书号)\s*[:：]?\s*[a-z0-9_.+\-]{5,}",
    re.I,
)
_PHONE = re.compile(r"(?<!\d)(?:\+?86[ -]?)?1[3-9][0-9*](?:[ -]?[0-9*]){8}(?!\d)")
_STATE = re.compile(r"\s*(?:window\.)?__INITIAL_STATE__\s*=\s*(\{.*\})\s*;?\s*", re.S)
_JS_VALUE = re.compile(r'"(?:[^"\\]++|\\.)*"|\bundefined\b')


def _text(value):
    return _compact_text(value) if isinstance(value, str) else ""


def _safe(value, tokens, limit):
    lines = []
    for line in _text(value).splitlines():
        if _IDENTIFIER.search(line) or _SENSITIVE.search(line) or any(t in line for t in tokens):
            continue
        lines.append(_PHONE.sub("[已隐藏]", line))
    return "\n".join(lines)[:limit].strip()


def _dict(value):
    return value if isinstance(value, dict) else {}


def _list(value):
    return value if isinstance(value, list) else []


def _select(root, selector):
    element = root.select_one(selector) if root else None
    return element.get_text(" ", strip=True) if element else ""


class _Mismatch(ValueError):
    pass


def _detail(soup, nid):
    """Only the exact note map entry is evidence. Never search arbitrary nested objects."""
    entry = note = None
    for script in soup.find_all("script", limit=128):
        match = _STATE.fullmatch(script.string or "")
        if not match or script.parent.name not in {"head", "body", "html", "[document]"}:
            continue
        if entry is not None:
            raise _Mismatch
        # Some initial states have JS undefined values. Leave literals inside strings intact.
        source = _JS_VALUE.sub(lambda m: "null" if m[0] == "undefined" else m[0], match[1])
        state = _dict(json.loads(source))
        notes = _dict(_dict(state.get("note")).get("noteDetailMap"))
        entry = _dict(notes.get(nid))
        note = _dict(entry.get("note"))
        if (notes and not entry) or note.get("noteId", nid) != nid or note.get("id", nid) != nid:
            raise _Mismatch
    return entry or {}, note or {}


def _meta(soup, nid):
    fields = {}
    if not soup.head and soup.body:
        return {}, [], False
    for tag in (soup.head or soup).find_all("meta", limit=128):
        if tag.parent.name not in {"head", "html", "[document]"}:
            continue
        key = (tag.get("property") or tag.get("name") or "").lower()
        if key and tag.get("content"):
            fields.setdefault(key, []).append(tag["content"])
    urls = list(fields.get("og:url", ()))
    canonical = (soup.head or soup).select_one('link[rel="canonical"][href]')
    if canonical:
        urls.append(canonical["href"])
    for address in urls:
        if address.startswith(xhs_url.REDNOTE + "/"):
            address = xhs_url.ORIGIN + address[len(xhs_url.REDNOTE) :]
        if xhs_url.note_id(address) != nid:
            raise _Mismatch
    return {key: values[0] for key, values in fields.items()}, fields.get("og:image", []), bool(urls)


def _visibility(root, entry, note):
    public = unknown = False
    for obj in (entry, note):
        for key in (
            "isPrivate",
            "private",
            "friendsOnly",
            "onlyMe",
            "isHidden",
            "isPaid",
            "paywall",
            "needPay",
            "isPay",
            "isPayNote",
            "paid",
            "isMemberOnly",
            "requiresPayment",
            "isDeleted",
        ):
            if obj.get(key):
                return "restricted"
        if "isPublic" in obj:
            if obj["isPublic"] is False:
                return "restricted"
            public |= obj["isPublic"] is True
            unknown |= obj["isPublic"] is not True
        for key in ("visibility", "visibleScope", "privacy", "viewPermission", "accessLevel"):
            if key not in obj:
                continue
            value = _text(obj[key]).casefold()
            if value in ("public", "everyone", "公开", "公开可见", "所有人可见"):
                public = True
            elif value in (
                "private",
                "friends",
                "followers",
                "only_me",
                "self",
                "limited",
                "paid",
                "subscribers",
            ) or _RESTRICTED.search(value):
                return "restricted"
            else:
                unknown = True
    if root:
        for badge in root.select(".note-visibility, .visibility-label, .privacy-tag", limit=8):
            if badge.find_parent(class_=re.compile(r"comment|reply|desc|title|share|author|profile")) or (
                badge.find_parent(id=["detail-title", "detail-desc"])
                or badge.find_parent(attrs={"role": "button"})
            ):
                continue
            label = badge.get_text(strip=True)
            if label in ("公开可见", "所有人可见", "公开", "Public"):
                public = True
            elif _RESTRICTED.search(label):
                return "restricted"
            else:
                unknown = True
    if unknown:
        return "unverified"
    return "public" if public else ""


def _published(value):
    if type(value) is int and 10**9 <= value < 10**13:
        seconds = value / 1000 if value >= 10**12 else value
        return datetime.fromtimestamp(seconds, timezone(timedelta(hours=8))).isoformat(timespec="minutes")
    match = re.match(
        r"^(?:发布于\s*)?(\d{4}[-/]\d{1,2}[-/]\d{1,2}(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d\d:\d\d)?)?)",
        _text(value),
    )
    return match[1] if match else ""


def _likes(value):
    if type(value) is int:
        return max(0, min(10**9, value))
    match = re.fullmatch(r"(\d{1,9}(?:\.\d{1,3})?)(万|千|[kKwW])?\+?", _text(value))
    if not match:
        return 0
    scale = {"万": 10000, "w": 10000, "千": 1000, "k": 1000}.get((match[2] or "").lower(), 1)
    return min(10**9, int(float(match[1]) * scale))


def _state_comments(entry, nid, author_id):
    def row(comment, reply):
        user_id = _dict(comment.get("userInfo")).get("userId")
        author = (bool(author_id) and user_id == author_id) or comment.get("isAuthor") is True
        author |= "is_author" in _list(comment.get("showTags"))
        return comment.get("content"), author, reply, _likes(comment.get("likeCount"))

    comments = entry.get("comments")
    for item in (_list(comments) or _list(_dict(comments).get("list")))[:100]:
        if not isinstance(item, dict) or item.get("noteId", nid) != nid:
            continue
        yield row(item, False)
        for reply in _list(item.get("subComments"))[:50]:
            if isinstance(reply, dict) and reply.get("noteId", nid) == nid:
                yield row(reply, True)


def _dom_comments(root):
    if not root:
        return
    for item in root.select(".comments-container .comment-item, .comments-el .comment-item", limit=250):
        text = _select(item, ".content, .comment-content")
        author = _select(item, ".author-tag, .author .tag, .author .author-label") == "作者"
        reply = bool(item.find_parent(class_=["reply-container", "sub-comments", "reply-item"]))
        likes = _likes(_select(item, ".like-wrapper .count, .like-count"))
        yield text, author, reply, likes


def _comments(rows, tokens):
    tops, replies, seen = [], [], set()
    truncated = include_replies = False
    for raw, author, reply, likes in rows:
        text = _safe(raw, tokens, 300)
        if not reply:
            include_replies = bool(text) and ((text, False) in seen or len(tops) < _MAX_COMMENTS)
            if not include_replies:
                truncated = True
                continue
        if not include_replies or not text or (text, reply) in seen:
            continue
        seen.add((text, reply))
        truncated |= len(raw) > 300
        (replies if reply else tops).append({"text": text, "author": author, "reply": reply, "likes": likes})
    replies.sort(key=lambda row: (row["author"], row["likes"]), reverse=True)
    truncated |= len(replies) > _MAX_REPLIES
    return tops + replies[:_MAX_REPLIES], truncated


def _cdn_url(raw):
    if not isinstance(raw, str) or len(raw) > 2048:
        return ""
    url = raw.partition("?")[0]
    if not _CDN.fullmatch(url) or any(part in {".", ".."} for part in url.split("/")):
        return ""
    return url


def _media(note, root, meta_images):
    for item in _list(note.get("imageList"))[:32]:
        data = _dict(item)
        choices = [data.get("urlDefault"), data.get("url"), data.get("urlPre")]
        choices.extend(_dict(info).get("url") for info in _list(data.get("infoList"))[:8])
        for raw in choices:
            if url := _cdn_url(raw):
                yield url
                break
    if root:
        for tag in root.select(".swiper-slide img, .note-image img, img.note-image", limit=32):
            if not tag.find_parent(class_=re.compile(r"comment|reply|avatar|author|video|recommend")):
                if url := _cdn_url(tag.get("src") or tag.get("data-src")):
                    yield url
    for raw in meta_images:
        if url := _cdn_url(raw):
            yield url


def _gate(soup, authenticated):
    # A sentence in a post or a comment must not revoke the reader's login.
    for selector, status in (
        ("#captcha, .captcha-container, .verify-container, iframe[src*='captcha']", "challenge"),
        (".login-modal, .login-container, .login-mask", "expired" if authenticated else "login"),
    ):
        if soup.select_one(selector):
            return status
    for iframe in soup.find_all("iframe"):
        iframe.decompose()
    for node in soup.find_all(string=_GATE):
        if node.find_parent(id=["detail-title", "detail-desc"]) or node.find_parent(
            class_=re.compile(r"comment|reply|author|desc|title")
        ):
            continue
        if _CHALLENGE.search(node):
            return "challenge"
        if _LOGIN.search(node):
            return "expired" if authenticated else "login"
    return ""


def _extract(source, url, authenticated):
    nid = xhs_url.note_id(url)
    tokens = [v for k, v in parse_qsl(url.partition("?")[2]) if k == "xsec_token"]
    soup = BeautifulSoup(source, "html.parser")
    for tag in soup.find_all(style=re.compile(r"(?:display\s*:\s*none|visibility\s*:\s*hidden)", re.I)):
        if tag.parent:
            tag.decompose()
    for tag in soup.select('[hidden], [aria-hidden="true"], template, noscript, nav, aside, footer'):
        if tag.parent:
            tag.decompose()
    # Check negative controls before discarding buttons. A subscribe/pay button
    # cannot be treated as evidence that the surrounding text is public.
    for control in soup.select("button, [role=button]"):
        text = control.get_text(" ", strip=True) + " " + str(control.get("aria-label", ""))
        if _RESTRICTED.search(text):
            return {"status": "restricted"}, []
        if _CHALLENGE.search(text):
            return {"status": "challenge"}, []
        control.decompose()
    entry, note = _detail(soup, nid)
    for tag in soup.find_all(["script", "style", "textarea", "button", "pre", "code"]):
        tag.decompose()
    root = soup.select_one("#noteContainer, #note-container, .note-container, .note-detail")
    if root and root.get("data-note-id", nid) != nid:
        return {"status": "unverified"}, []
    access = _visibility(root, entry, note)
    if _RESTRICTED.search(soup.get_text(" ", strip=True)) or access == "restricted":
        return {"status": "restricted"}, []
    if gate := _gate(soup, authenticated):
        return {"status": gate}, []
    for tag in soup.find_all("form"):
        tag.decompose()
    # Only a successful, parameter-free anonymous request proves public access.
    # A share key can grant access independently of any logged-in session.
    needs_public_marker = authenticated or "?" in url
    if access == "unverified" or (needs_public_marker and access != "public"):
        return {"status": "unverified"}, []
    meta, images, matched = _meta(soup, nid)
    user = _dict(note.get("user"))
    author = _text(user.get("nickname"))
    if root and not author:
        for name in root.select(".author .username, .author-wrapper .username", limit=8):
            if not name.find_parent(class_=re.compile(r"comment|reply|account|profile|recommend")):
                author = name.get_text(" ", strip=True)
                break
    area = root or (soup if matched else None)
    title = _text(note.get("title")) or _select(area, "#detail-title")
    body = _text(note.get("desc")) or _select(area, "#detail-desc")
    published = _published(note.get("time")) or _published(
        _select(root, ".note-content .date, .bottom-container .date")
    )
    video = note.get("type") == "video" or bool(root and root.select_one(".video-container, .note-video"))
    preview = False
    if matched:
        title = title or re.sub(r"\s*-\s*小红书$", "", meta.get("og:title", ""))
        author = author or meta.get("author", "")
        published = published or _published(meta.get("article:published_time"))
        video |= meta.get("og:type", "").startswith("video")
        if not body and not note and not authenticated and title:
            body = meta.get("og:description") or meta.get("description", "")
            preview = bool(body)
    media = [] if video else list(dict.fromkeys(_media(note, root, images if matched else [])))
    media = [item for item in media if not any(token in item for token in tokens)]
    text = _safe(body, tokens, 8000)
    safe_title = _safe(title, tokens, 200)
    if not text and not (safe_title and (media or video) and (note or root)):
        return {"status": "unavailable"}, []
    comments, truncated = _comments(
        [*_state_comments(entry, nid, user.get("userId")), *_dom_comments(root)], tokens
    )
    truncated |= preview or len(media) > _MAX_IMAGES or len(text) < len(body) or len(title) > 200
    truncated |= bool(_dict(entry.get("comments")).get("hasMore"))
    return {
        "status": "ok",
        "title": safe_title,
        "author": _safe(author, tokens, 64),
        "published": published,
        "text": text,
        "comments": comments,
        "video": video,
        "truncated": truncated,
        "preview_only": preview,
        "images": [],
    }, media[:_MAX_IMAGES]


def _jpeg(raw):
    with Image.open(io.BytesIO(raw), formats=("JPEG", "PNG", "WEBP")) as image:
        if (
            max(image.size) > 8192
            or image.width * image.height > 16_000_000
            or getattr(image, "is_animated", False)
        ):
            return ""
        image.thumbnail((1280, 1280))
        clean = ImageOps.exif_transpose(image).convert("RGB")
        clean.info.clear()
        for size, quality in ((1280, 78), (960, 70), (720, 65)):
            clean.thumbnail((size, size))
            buffer = io.BytesIO()
            clean.save(buffer, format="JPEG", quality=quality)
            if buffer.tell() <= _MAX_JPEG:
                return base64.b64encode(buffer.getvalue()).decode("ascii")
    return ""


async def _image(url, settings):
    try:
        _, _, raw = await xhs_url._get(
            url, settings, allowed={"image/jpeg", "image/png", "image/webp"}, limit=5 << 20
        )
        if raw:
            return await asyncio.to_thread(_jpeg, raw)
    except Exception:
        pass
    return ""


async def _result(source, url, settings, *, authenticated, images):
    if not source or len(source) > 6 << 20:
        return {"status": "unavailable"}
    try:
        result, media = await asyncio.to_thread(_extract, source, url, authenticated)
    except _Mismatch:
        return {"status": "unverified"}
    if images and media:
        # Two decoders at a time bound transient memory on large photographs.
        for index in range(0, len(media), 2):
            batch = await asyncio.gather(*(_image(item, settings) for item in media[index : index + 2]))
            result["images"].extend(image for image in batch if image)
        result["truncated"] |= len(result["images"]) != len(media)
    return result


async def _anonymous(url, settings, images):
    current = url
    for hop in range(2):
        status, location, raw = await xhs_url._get(
            current, settings, allowed={"text/html", "application/xhtml+xml"}, limit=MAX_BODY_BYTES
        )
        if status in REDIRECT_CODES:
            if location.startswith("/") and not location.startswith("//"):
                location = xhs_url.ORIGIN + location
            path = location.partition("?")[0]
            if path in (
                xhs_url.ORIGIN + "/login",
                xhs_url.REDNOTE + "/login",
                xhs_url.ORIGIN + "/website-login/error",
                xhs_url.REDNOTE + "/website-login/error",
            ):
                return {"status": "login"}
            if path in (xhs_url.ORIGIN + "/404", xhs_url.REDNOTE + "/404"):
                return {"status": "unavailable"}
            if (
                hop
                or not location.startswith(xhs_url.REDNOTE + "/")
                or not xhs_url.same_note_redirect(current, location)
            ):
                return {"status": "unverified"}
            current = location
            continue
        if status == 401:
            return {"status": "login"}
        if status in {403, 429, 451, 461, 471}:
            return {"status": "challenge"}
        return await _result(
            raw.decode("utf-8", "replace"), url, settings, authenticated=False, images=images
        )
    return {"status": "unavailable"}


async def read_public(url: str, settings, *, images=True) -> dict:
    """Attempt the bare permalink first. Never retry an access denial or a challenge."""
    try:
        link = await xhs_url.resolve(url, settings)
        bare = xhs_url.public_url(link)
        result = await _anonymous(bare, settings, images)
        if link != bare and result["status"] in {"login", "unavailable"}:
            result = await _anonymous(link, settings, images)
        return result
    except Exception:
        return {"status": "unavailable"}


async def extract_page(page, url: str, settings, *, authenticated: bool, images: bool) -> dict:
    """The browser service enforces redirect provenance and navigation policy."""
    try:
        link = xhs_url.candidate(url)
        if not xhs_url.note_id(link) or not xhs_url.same_note_redirect(link, page.url):
            return {"status": "unverified"}
        source = await page.content()
        if not xhs_url.same_note_redirect(link, page.url):
            return {"status": "unverified"}
        return await _result(source, link, settings, authenticated=authenticated, images=images)
    except Exception:
        return {"status": "unavailable"}
