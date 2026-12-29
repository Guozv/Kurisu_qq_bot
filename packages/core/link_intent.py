"""Recognize explicit requests to read one public web page."""
from __future__ import annotations

import ipaddress
import re
import unicodedata
from dataclasses import dataclass, field
from urllib.parse import unquote_plus, urlsplit, urlunsplit

from packages.core.network import destination_allowed

# urlsplit normally retains the last 128 input strings, including secrets from
# rejected requests. Use the same parser without its process-wide cache.
_split_untrusted = getattr(urlsplit, "__wrapped__", urlsplit)
# Only the dedicated, transient note reader handles these navigation targets.
# A short code may itself resolve to a signed share. Keep bare permalinks public.
_XHS_SHARE = re.compile(
    r"https?://(?:www\.)?(?:xhslink\.com\.?(?=[:/?#]|$)|"
    r"(?:xiaohongshu|rednote)\.com\.?(?=[:/?#])[^?#]*[?#])", re.I,
)

MAX_LINK_LENGTH = 2048
MAX_QUESTION_LENGTH = 1000
USAGE = "请发一个公开网页链接，例如 #读链接 https://example.org/ 讲了什么？"
_PUBLIC_ONLY = "只能读取使用标准端口的公开 HTTP 或 HTTPS 链接。"
_PRIVATE_LINK = "链接包含登录凭据或私人参数，请换成公开链接。"
_INTERNAL_SUFFIXES = (".local", ".localhost", ".internal", ".lan", ".home", ".corp", ".onion", ".arpa")
_AUTHORITY = re.compile(r"(?P<host>\[[^\]]+\]|[^:\[\]]+)(?::(?P<port>[0-9]+))?\Z")
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
_NUMERIC_LABEL = re.compile(r"(?:[0-9]+|0x[0-9a-f]+)\Z")
_PRIVATE_PATH = re.compile(
    r"(?:^|/)(?:reset-password|password-reset|magic-link|verify-email|oauth2?/callback|sso/callback)(?:/|$)", re.I,
)
_PRIVATE_DATA = re.compile(
    r"(?:[\w.+-]+@[\w.-]+\.[a-z]{2,}|\b(?:sk-|gh[pousr]_|github_pat_|xox[baprs]-)[\w-]{12,}|"
    r"\beyJ[\w-]{5,}\.[\w-]+\.[\w-]+|\bBearer\s+[a-z0-9._-]+)", re.I,
)
_PRIVATE_KEYS = {
    "apikey", "accesstoken", "auth", "authtoken", "clientsecret", "code", "credential", "csrf", "email", "idtoken",
    "jwt", "key", "password", "passwd", "phone", "qq", "refreshtoken", "session", "sessionid", "sig", "signature",
    "sso", "state", "ticket", "token",
}
_PRIVATE_KEY_PARTS = re.compile(r"(?:token|secret|password|signature|credential|session|authorization)")
_URL = re.compile(r"(?<![A-Za-z0-9_@/?=:+.\-])https?://[^\s<>\"'`「」『』〈〉《》【】（）“”‘’，。！？、；：]+", re.I)
_EDGE = " \t\r\n:：,，。；;、<>（）()【】[]《》「」『』‘’“”`"
_READ_ACTION = r"(?:阅读|读|查看|看看|看一下|看下|打开|总结|概括|提炼|解释|解读|翻译|分析|说说|讲讲)"
_LEADING_REQUEST = re.compile(
    rf"^(?:(?:请|能不能|能否|能|可以|麻烦你?|帮我|给我)\s*){{1,5}}{_READ_ACTION}|"
    rf"^{_READ_ACTION}(?:一下|一遍|下)?(?:并|和|再){_READ_ACTION}(?:一下|一遍|下)?$|"
    rf"^{_READ_ACTION}(?:一下|一遍|下)?\s*(?:(?:下方|下面|以下)?(?:这(?:个|篇|条|份|页)?|该)?"
    r"(?:链接|网址|网页|页面|文章|文档|帖子|正文|内容)?)(?:的.{1,30})?$|"
    r"^(?:(?:请问|我想知道|我想了解|想问一下)\s*)?(?:这(?:个|篇|条|份|页)?|该)(?:链接|网址|网页|页面|文章|文档|帖子).{0,30}"
    r"(?:讲|说|写|介绍|内容|重点|要点|意思|总结|翻译|概括|可信|真假|提到|包括)|"
    r"^(?:please\s+|(?:can|could|would) you\s+)?(?:read|summari[sz]e|explain|translate|open)"
    r"(?:\s+(?:this|the|it|link|page|article|website|for|me|please))*\s*[?。？]?$", re.I | re.S,
)
_FOLLOWING_QUESTION = re.compile(
    r"[？?]|是否|什么|啥|多少|怎么|哪[个里些项]|为何|如何|能否|要点|重点|"
    r"(?:吗|么|呢)[。！!\s]*$|\b(?:what|which|where|when|why|how)\b", re.I,
)
_NO_FETCH = re.compile(
    r"(?:别|不要|不用|无需|不必|禁止)\s*(?:打开|阅读|读|访问|联网|上网|抓取|下载|点击)|"
    r"\b(?:don't|do not|without)\s+(?:open(?:ing)?|fetch(?:ing)?|read(?:ing)?|visit(?:ing)?|brows(?:e|ing))\b", re.I,
)


@dataclass(frozen=True)
class LinkRequest:
    url: str = field(repr=False)
    question: str = field(default="", repr=False)


class LinkIntentError(ValueError):
    """Safe error text that does not echo the supplied URL."""


def _decoded_component(value: str) -> str:
    # Check common nested encodings without changing what will be fetched.
    for _ in range(4):
        decoded = unquote_plus(value)
        if decoded == value:
            return unicodedata.normalize("NFKC", decoded)
        value = decoded
    raise LinkIntentError(_PRIVATE_LINK)


def _validate_parameters(path: str, query: str) -> None:
    path = _decoded_component(path)
    query = _decoded_component(query)
    if _PRIVATE_PATH.search(path) or _PRIVATE_DATA.search(path) or _XHS_SHARE.search(path) or _XHS_SHARE.search(query):
        raise LinkIntentError(_PRIVATE_LINK)
    # Split again after decoding so both ordinary and escaped names are checked.
    for component in re.split(r"[?&;]", query):
        name, separator, value = component.partition("=")
        key = re.sub(r"[^a-z0-9]", "", name.casefold())
        if _PRIVATE_DATA.search(component) or (
            separator and value and (key in _PRIVATE_KEYS or _PRIVATE_KEY_PARTS.search(key))
        ):
            raise LinkIntentError(_PRIVATE_LINK)


def _public_host(value: str) -> str:
    if value.startswith("["):
        try:
            address = ipaddress.IPv6Address(value[1:-1])
        except ValueError as exc:
            raise LinkIntentError(_PUBLIC_ONLY) from exc
        if not destination_allowed(str(address)) or address.is_reserved or address.sixtofour or address.teredo:
            raise LinkIntentError(_PUBLIC_ONLY)
        return f"[{address.compressed}]"
    try:
        host = value.encode("idna").decode("ascii").casefold().removesuffix(".")
    except (UnicodeError, ValueError) as exc:
        raise LinkIntentError(_PUBLIC_ONLY) from exc
    try:
        address = ipaddress.IPv4Address(host)
    except ValueError:
        labels = host.split(".")
        if (len(labels) < 2 or len(host) > 253 or host.endswith(_INTERNAL_SUFFIXES)
                or any(not _LABEL.fullmatch(label) for label in labels)
                or all(_NUMERIC_LABEL.fullmatch(label) for label in labels)):
            raise LinkIntentError(_PUBLIC_ONLY) from None
        return host
    if not destination_allowed(str(address)):
        raise LinkIntentError(_PUBLIC_ONLY)
    return str(address)


def normalize_link_url(value: str) -> str:
    """Canonicalize a candidate URL before separately resolving its public addresses."""
    if (not isinstance(value, str) or not 1 <= len(value) <= MAX_LINK_LENGTH or "\\" in value
            or any(ch.isspace() or unicodedata.category(ch).startswith("C") for ch in value)):
        raise LinkIntentError(_PUBLIC_ONLY)
    if _XHS_SHARE.search(value):
        raise LinkIntentError(_PRIVATE_LINK)
    try:
        parsed = _split_untrusted(value)
    except ValueError as exc:
        raise LinkIntentError(_PUBLIC_ONLY) from exc
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise LinkIntentError(_PUBLIC_ONLY)
    if "@" in parsed.netloc:
        raise LinkIntentError(_PRIVATE_LINK)
    authority = _AUTHORITY.fullmatch(parsed.netloc)
    if authority is None or "%" in parsed.netloc:
        raise LinkIntentError(_PUBLIC_ONLY)
    expected_port = "443" if parsed.scheme == "https" else "80"
    if authority["port"] not in {None, expected_port}:
        raise LinkIntentError(_PUBLIC_ONLY)
    _validate_parameters(parsed.path, parsed.query)
    host = _public_host(authority["host"])
    return urlunsplit((parsed.scheme, host, parsed.path, parsed.query, ""))


def _strip_link_end(value: str) -> str:
    value = value.rstrip(".,;:!?")
    while value.endswith((")", "]", "}")):
        close = value[-1]
        open_ = {")": "(", "]": "[", "}": "{"}[close]
        if value.count(close) <= value.count(open_):
            break
        value = value[:-1]
    return value


def _reading_phrase(value: str) -> bool:
    return bool(_LEADING_REQUEST.search(value))


def extract_link_request(text: str, *, explicit: bool = False) -> LinkRequest | None:
    """Read the current message only; prefixed chat and commands are routed separately."""
    if not isinstance(text, str) or len(text) > 6000:
        if explicit:
            raise LinkIntentError(USAGE)
        return None
    text = text.strip()
    if not explicit and text.startswith(("#", "/")):
        return None
    matches = list(_URL.finditer(text))
    if not matches:
        if explicit:
            raise LinkIntentError(USAGE)
        return None

    first, last = matches[0], matches[-1]
    before, after = text[:first.start()].strip(_EDGE), text[last.end():].strip(_EDGE)
    # A copied Markdown hyperlink with no other prose behaves like a bare URL.
    if re.fullmatch(r"\s*\[[^\]\n]{1,160}\]\(\s*", text[:first.start()]):
        before = ""
    url_first = not before and (not after or _reading_phrase(after) or _FOLLOWING_QUESTION.search(after))
    if not (explicit or url_first or _reading_phrase(before)):
        return None
    if _NO_FETCH.search(before) or _NO_FETCH.search(after):
        if explicit:
            raise LinkIntentError("已取消读取，请直接发希望读取的公开链接。")
        return None
    if len(matches) != 1:
        raise LinkIntentError("一次只能读取一个链接，请分开发送。")
    question = "\n".join(part for part in (before, after) if part)
    if len(question) > MAX_QUESTION_LENGTH:
        raise LinkIntentError("问题太长，请控制在 1,000 字以内。")
    return LinkRequest(normalize_link_url(_strip_link_end(first[0])), question)
