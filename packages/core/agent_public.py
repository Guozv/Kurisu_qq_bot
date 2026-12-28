"""Read-only public tools. Targets are derived solely from the current owner text."""

from __future__ import annotations

import asyncio
import json
import os
import re
import xml.etree.ElementTree as ET
from urllib.parse import urlencode, quote

import httpx

from packages.core.agent_store import REPO
from packages.core.link_intent import normalize_link_url
from packages.core.link_reader import (
    LinkReadUnavailable,
    LinkReader,
    MAX_BODY_BYTES,
    _body,
    _validate_url,
    _content_type,
    _extract,
    UNREACHABLE,
    UNSAFE_ADDRESS,
    TOO_LARGE,
)
from packages.core.memory_privacy import contains_private_link, redact_privacy

GIT_URL = re.compile(r"^https?://github\.com/([\w.-]+/[\w.-]+?)(?:\.git)?(?:/([^?#]*))?(?:\?.*)?$", re.I)
GIT_TEXT = re.compile(r"(?<![a-z0-9_])github\s*[:：]?\s*([a-z0-9_.-]+/[a-z0-9_.-]+)", re.I)
PAPER_ID = re.compile(r"\d{4}\.\d{4,5}(?:v\d+)?")
PUBLIC_URL = re.compile(r"https?://[^\s<>，。；！）、]+", re.I)
_DANGEROUS_QUERY = re.compile(
    r"[@#/:\\]|微信|QQ号|手机号|群号|邮箱|我|你的|这篇|那篇|当前|之前|刚才|上次|内部|文档|文件|记忆|项目|附件|私聊|邮件|聊天|账户|学号|个人|本地|(?:\d[ ().-]*){7,}",
    re.I,
)
_GIT_EVENTS = {"issues": "议题", "pulls": "合并请求", "commits": "提交", "tags": "标签", "releases": "发布"}


def target_url(text):
    urls = PUBLIC_URL.findall(text)
    return normalize_link_url(urls[0].rstrip(".,;!")) if len(urls) == 1 else ""


def github_actions(text):
    return [
        label
        for pattern, label in [
            (r"(?<![a-z])pr(?![a-z])|pull request|合并请求", "pulls"),
            (r"issue|议题", "issues"),
            (r"commit|提交", "commits"),
            (r"(?<![a-z])tag(?![a-z])|标签", "tags"),
            (r"release|发布|版本", "releases"),
        ]
        if re.search(pattern, text, re.I)
    ]


def github_request(text, *, intent=None):
    url = target_url(text)
    match = GIT_URL.match(url) if url else GIT_TEXT.search(text)
    if not match or (not url and PUBLIC_URL.search(text)):
        return None
    repo = match[1].removesuffix(".git").rstrip(".")
    if not REPO.fullmatch(repo) or ".." in repo:
        return None
    tail = (match[2] or "").strip("/") if url else ""
    base = "https://api.github.com/repos/" + repo
    if intent is not None:
        text = intent
    if issue := re.fullmatch(r"(issues|pull)/([1-9]\d{0,9})(?:/files)?", tail):
        kind = "issues" if issue[1] == "issues" else "pulls"
        files = kind == "pulls" and (tail.endswith("/files") or re.search("文件|改了什么|diff", text, re.I))
        return (
            base + f"/{kind}/{issue[2]}" + ("/files" if files else ""),
            repo,
            "files" if files else kind,
            issue[2],
        )
    if commit := re.fullmatch(r"commit/([0-9a-fA-F]{7,40})", tail):
        return base + "/commits/" + commit[1], repo, "commits", commit[1]
    if file := re.fullmatch(r"blob/([\w.-]+)/([\w./+-]+)", tail):
        if ".." in tail or not file[2].strip("/"):
            return None
        return (
            base + "/commits?" + urlencode({"path": file[2], "sha": file[1], "per_page": 5}),
            repo,
            "commits",
            "",
        )
    if tail and tail not in {*_GIT_EVENTS, "releases/latest"}:
        return None
    kind = tail.split("/")[0] if tail else ""
    if not kind and (actions := github_actions(text)):
        kind = actions[0]
    if not kind:
        return base, repo, "repo", ""
    if kind in ("issues", "pulls") and (
        num := re.search(r"(?:issue|pr|议题|合并请求)\s*#?([1-9]\d{0,9})", text, re.I)
    ):
        return base + f"/{kind}/{num[1]}", repo, kind, num[1]
    return base + f"/{kind}?per_page=10", repo, kind, ""


def paper_topic(text):
    if paper := re.search(r"(?i)arxiv(?:\.org/(?:abs|pdf)/|[\s:：]+)(\d{4}\.\d{4,5}(?:v\d+)?)", text):
        return paper[1]
    # Do not let the model invent a search term from private context.
    if len(text) > 220 or re.search(r"我的|你们的|我们的|\b(?:my|our|private)\b", text, re.I):
        return ""
    term = re.sub(
        r"^(?:麻烦|请|帮我|给我|替我|在|上|查找|查询|搜索|检索|找|搜|查|一下|推荐|最近|最新|论文|arxiv|文献|[ ：:])+",
        "",
        text,
        flags=re.I,
    )
    term = re.sub(r"^(?:一下|一篇|几篇|有关|关于|[ ：:])+", "", term)
    term = re.sub(r"(?:领域|相关|的|最新|论文|文献|推荐|[ ?？。！])+$", "", term)
    if not 2 <= len(term) <= 120 or _DANGEROUS_QUERY.search(term) or not re.fullmatch(r"[\w +.,()\-]+", term):
        return ""
    return term


def _public(value, limit=400):
    if not isinstance(value, str) or contains_private_link(value):
        return ""
    return redact_privacy(" ".join(value.split()), limit=limit)


def github_rows(data, repo, kind, identifier):
    base = "https://github.com/" + repo
    if kind == "repo":
        return [
            dict(
                url=base,
                title=repo,
                description=_public(data.get("description")),
                stars=int(data.get("stargazers_count") or 0),
                language=_public(data.get("language")),
                updated=_public(data.get("pushed_at")),
            )
        ]
    items = data if isinstance(data, list) else [data]
    results = []
    for item in items:
        if not isinstance(item, dict) or item.get("draft") or (kind == "issues" and item.get("pull_request")):
            continue
        if kind == "files":
            title = item.get("filename")
            detail = f"+{int(item.get('additions', 0))} -{int(item.get('deletions', 0))}"
            url = base + "/pull/" + identifier + "/files"
            date = ""
        elif kind == "commits":
            if not re.fullmatch(r"[\da-f]{7,40}", item.get("sha", "")):
                continue
            commit = item.get("commit", {})
            title = item["sha"][:10]
            detail = commit.get("message", "")
            date = (commit.get("committer") or {}).get("date", "")
            url = base + "/commit/" + item["sha"]
        elif kind in ("issues", "pulls"):
            number = int(item["number"])
            title = f"#{number} " + item["title"]
            detail = str(item.get("state", "")) + " " + (item.get("body") or "")
            date = item.get("updated_at", "")
            url = base + ("/pull/" if kind == "pulls" else "/issues/") + str(number)
        else:
            tag = item["tag_name"] if kind == "releases" else item["name"]
            title = tag
            detail = item.get("body", "")
            date = item.get("published_at", "")
            url = base + ("/releases/tag/" if kind == "releases" else "/tree/") + quote(tag, safe="")
        results.append(
            dict(
                title=_public(title, 150),
                text=_public(detail, 1300 if identifier else 380),
                updated=_public(date),
                url=normalize_link_url(url),
            )
        )
        if len(results) == 5:
            break
    return results


class _AuthorizedReader(LinkReader):
    def __init__(self, settings, allowed):
        super().__init__(settings)
        self.allowed = allowed

    async def _resolve(self, client, host, port):
        result = await super()._resolve(client, host, port)
        if not self.allowed():
            raise LinkReadUnavailable(UNSAFE_ADDRESS)
        return result


async def api_bytes(settings, url, allowed):
    if not allowed():
        raise LinkReadUnavailable(UNSAFE_ADDRESS)
    reader = _AuthorizedReader(settings, allowed)
    target = _validate_url(url)
    if target.scheme != "https" or target.host not in ("api.github.com", "export.arxiv.org"):
        raise LinkReadUnavailable(UNSAFE_ADDRESS)
    async with httpx.AsyncClient(
        follow_redirects=False,
        trust_env=False,
        timeout=9,
        headers={"User-Agent": "Kurisu-public-reader/1.0", "Accept-Encoding": "identity"},
    ) as client:
        response = await reader._fetch(client, target, accept="application/json, application/atom+xml")
        try:
            if response.status_code != 200 or not allowed():
                raise LinkReadUnavailable(UNREACHABLE)
            raw = await _body(response, MAX_BODY_BYTES)
            if not allowed():
                raise LinkReadUnavailable(UNSAFE_ADDRESS)
            return raw
        finally:
            await response.aclose()


async def github(settings, target, allowed):
    url, repo, kind, identifier = target
    raw = await api_bytes(settings, url, allowed)
    return dict(source=normalize_link_url(url), records=github_rows(json.loads(raw), repo, kind, identifier))


def _papers(body):
    if re.search(b"<!DOCTYPE|<!ENTITY", body, re.I):
        raise LinkReadUnavailable(UNREACHABLE)
    root = ET.fromstring(body.decode("utf-8"))
    records = []
    for item in root.findall("{*}entry")[:5]:
        pid = item.findtext("{*}id", "").rsplit("/", 1)[-1]
        if not PAPER_ID.fullmatch(pid):
            continue
        records.append(
            dict(
                id=pid,
                title=_public(item.findtext("{*}title", ""), 250),
                authors=[_public(a.findtext("{*}name", ""), 60) for a in item.findall("{*}author")[:5]],
                summary=_public(item.findtext("{*}summary", ""), 950),
                published=_public(item.findtext("{*}published", ""), 32),
                url="https://arxiv.org/abs/" + pid,
            )
        )
    return records


async def papers(settings, query, allowed, *, recent=False):
    params = {"id_list": query} if PAPER_ID.fullmatch(query) else {"search_query": "all:" + query}
    if recent and "search_query" in params:
        params.update(sortBy="submittedDate", sortOrder="descending")
    url = "https://export.arxiv.org/api/query?" + urlencode({**params, "max_results": 5})
    raw = await api_bytes(settings, url, allowed)
    return dict(source="arXiv", records=_papers(raw))


class _PageBridge:
    """No browser requests reach the network. Fulfil same-origin GETs via the pinned reader."""

    def __init__(self, settings, url, allowed, client):
        self.reader = _AuthorizedReader(settings, allowed)
        self.url = _validate_url(url)
        self.allowed = allowed
        self.client = client
        self.remaining = 24
        self.byte_limit = 6 * 1024**2
        self.loaded = False
        self.lock = asyncio.Lock()

    async def handle(self, route):
        req = route.request
        allowed_types = {"document", "script", "xhr", "fetch"}
        try:
            url = _validate_url(req.url)
            if (
                req.method != "GET"
                or req.resource_type not in allowed_types
                or (url.scheme, url.host, url.port) != (self.url.scheme, self.url.host, self.url.port)
                or (req.resource_type == "document" and (self.loaded or url != self.url))
            ):
                raise LinkReadUnavailable(UNSAFE_ADDRESS)
            async with self.lock:
                if self.remaining <= 0 or self.byte_limit <= 0 or not self.allowed():
                    raise LinkReadUnavailable(TOO_LARGE)
                self.remaining -= 1
                response = await self.reader._fetch(self.client, url, accept="*/*")
                try:
                    mime = _content_type(response)
                    if not response.is_success or not mime or not self.allowed():
                        raise LinkReadUnavailable(UNREACHABLE)
                    if req.resource_type == "document":
                        if mime not in ("text/html", "application/xhtml+xml") or self.loaded:
                            raise LinkReadUnavailable(UNREACHABLE)
                        self.loaded = True
                    raw = await _body(response, min(self.byte_limit, MAX_BODY_BYTES))
                    self.byte_limit -= len(raw)
                    if not self.allowed():
                        raise LinkReadUnavailable(UNSAFE_ADDRESS)
                    headers = {
                        "Content-Type": response.headers["content-type"],
                        "Content-Security-Policy": "default-src 'none'; script-src 'self' 'unsafe-inline'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-src 'none'; worker-src 'none'",
                    }
                    await route.fulfill(status=200, headers=headers, body=raw)
                    return
                finally:
                    await response.aclose()
        except Exception:
            await route.abort()


async def render_dynamic(settings, url, allowed, *, links=False):
    """Fresh browser profile, no login or inherited secrets, no off-site scripts or redirects."""
    try:
        from playwright.async_api import async_playwright

        if not allowed():
            raise LinkReadUnavailable(UNSAFE_ADDRESS)
        async with (
            asyncio.timeout(22),
            httpx.AsyncClient(
                headers={"User-Agent": "Kurisu-public-reader/1.0", "Accept-Encoding": "identity"},
                timeout=6,
                trust_env=False,
                follow_redirects=False,
            ) as client,
            async_playwright() as pw,
        ):
            bridge = _PageBridge(settings, url, allowed, client)
            browser = await pw.chromium.launch(
                env={k: os.environ[k] for k in ("PATH", "LD_LIBRARY_PATH", "LANG", "TZ") if k in os.environ},
                args=[
                    "--no-proxy-server",
                    "--host-resolver-rules=MAP * ~NOTFOUND",
                    "--disable-background-networking",
                    "--disable-quic",
                    "--disable-extensions",
                    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                ],
            )
            try:
                ctx = await browser.new_context(
                    accept_downloads=False, service_workers="block", permissions=[]
                )
                await ctx.route("**/*", bridge.handle)
                await ctx.route_web_socket("**/*", lambda ws: ws.close())
                page = await ctx.new_page()
                await page.goto(str(bridge.url), wait_until="networkidle", timeout=15500)
                if not bridge.loaded or not allowed():
                    raise LinkReadUnavailable(UNSAFE_ADDRESS)
                html = await page.evaluate("()=>document.documentElement.outerHTML.slice(0, 1200000)")
                if not allowed():
                    raise LinkReadUnavailable(UNSAFE_ADDRESS)
                return await asyncio.to_thread(_extract, bridge.url, "text/html", html.encode(), "utf-8", "", links=links)
            finally:
                await browser.close()
    except Exception:
        raise LinkReadUnavailable(UNREACHABLE) from None
