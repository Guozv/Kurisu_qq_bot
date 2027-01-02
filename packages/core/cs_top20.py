"""Track HLTV Top 20 Players of the Year announcements and serve group notifications & board lookup."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import unicodedata
from contextlib import closing, nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

import httpx
from bs4 import BeautifulSoup

from packages.core.model_center import pins
from packages.core.model_center.runtime import bind
from packages.core.cs_hltv import HLTV_ORIGIN, HltvError, _clean
from packages.core.hltv_news import HLTV_RSS_URL
from packages.core.llm import LLMUnavailable
from packages.core import top20_posters

_LOG = logging.getLogger(__name__)

POLL_SECONDS = 180
BOARD_CACHE_SECONDS = 600
DELIVERY_SECONDS = 6 * 3600
FRESH_WINDOW_SECONDS = 24 * 3600
SUBSCRIBE_GRACE_SECONDS = 3600

_TOP20_TITLE = re.compile(
    r"^Top\s+20\s+players\s+of\s+(20\d{2})\s*:\s*(.+?)\s*\(\s*#?([1-9]|1[0-9]|20)\s*\)\s*$",
    re.I,
)
_ARTICLE_LINK = re.compile(
    r"https://www\.hltv\.org/news/([1-9][0-9]{0,10})/[a-z0-9_-]{1,230}/?\Z",
    re.I | re.ASCII,
)
_ARCHIVE_HREF = re.compile(
    r"^/news/([1-9][0-9]{0,10})/[a-z0-9_-]{1,230}/?\Z",
    re.I | re.ASCII,
)
_DECLARATION = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.I)
_ACCEPTED_TYPES = {"application/rss+xml", "application/xml", "text/xml"}
_MAX_RSS_BYTES = 256 * 1024
_TRAILING_DATE_COMMENTS = re.compile(r"\s+\d{4}-\d{2}-\d{2}(?:\s+\d+\s+comments?)?\s*$", re.I)
_YYYY_MM_DD = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")
_DEDUPE_RE = re.compile(r"cs:top20:(20\d{2}):([1-9]|1\d|20):group:([1-9][0-9]{0,18})\Z")

SCHEMA = """
CREATE TABLE IF NOT EXISTS cs_top20_subscriptions (
    group_id INTEGER PRIMARY KEY,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS cs_top20_entries (
    year INTEGER NOT NULL,
    rank INTEGER NOT NULL CHECK(rank BETWEEN 1 AND 20),
    article_id INTEGER NOT NULL,
    player TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    published_at REAL NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    PRIMARY KEY(year, rank)
);
CREATE TABLE IF NOT EXISTS cs_top20_deliveries (
    year INTEGER NOT NULL,
    rank INTEGER NOT NULL,
    group_id INTEGER NOT NULL,
    body TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY(year, rank, group_id)
);
"""

_SUMMARY_PROMPT = (
    "你是 CS2 赛事资讯编辑。根据给定的 HLTV 年度 Top 20 官方文章摘录，写一段简洁准确的中文播报正文。"
    "严格只依据提供材料，不得编造数据、战绩、奖项或预测人选。"
    "输出要求：2～4 句纯文本，总计 90～220 字，重点说明上榜核心表现、重要赛事荣誉/Rating 与明日之星推荐（Bold prediction，如有）；"
    "不要加开头的标题和名次行，不要加原文链接，不要使用 **加粗**、###、- 列表或任何 Markdown/QQ 控制符号。"
)


@dataclass(frozen=True, slots=True)
class Top20Entry:
    year: int
    rank: int
    article_id: int
    player: str
    title: str
    url: str
    published_at: float


@dataclass(frozen=True, slots=True)
class Top20Detail:
    lead: str = ""
    reasons: tuple[str, ...] = ()
    bold_prediction: str = ""
    highlights: str = ""


def _identifier(value) -> bool:
    return type(value) is int and 0 < value < 2**63


def _read_state(conn, namespace, key, default):
    row = conn.execute("SELECT value FROM state WHERE namespace=? AND key=?", (namespace, key)).fetchone()
    return json.loads(row[0]) if row else default


def _parse_pubdate(value) -> float | None:
    if not isinstance(value, str) or len(value) > 80:
        return None
    try:
        when = parsedate_to_datetime(value)
        if when.utcoffset() is not None and 2000 <= when.year <= 2099:
            return when.timestamp()
    except (TypeError, ValueError, OverflowError):
        pass
    return None


def _clean_text(value: str, limit: int = 160) -> str:
    cleaned = "".join(c for c in value[:1000] if not unicodedata.category(c).startswith("C"))
    cleaned = " ".join(cleaned.split())
    return re.sub(r"\[CQ:", "［CQ:", cleaned, flags=re.I)[:limit]


def parse_top20_title(title: str) -> tuple[int, str, int] | None:
    if not isinstance(title, str):
        return None
    cleaned = _clean_text(title, 180)
    match = _TOP20_TITLE.fullmatch(cleaned)
    if not match:
        return None
    year = int(match[1])
    player = match[2].strip()
    rank = int(match[3])
    if not player or player.casefold() in {"introduction", "final list", "down to the last three"}:
        return None
    if not (2013 <= year <= 2099 and 1 <= rank <= 20):
        return None
    return year, player, rank


def parse_top20_rss(payload: bytes) -> tuple[Top20Entry, ...]:
    if not isinstance(payload, (bytes, bytearray)) or len(payload) > _MAX_RSS_BYTES:
        raise HltvError("invalid")
    try:
        document = bytes(payload).decode("utf-8-sig")
        if _DECLARATION.search(document) or "\x00" in document:
            raise HltvError("invalid")
        root = ElementTree.fromstring(document)
    except (UnicodeError, ElementTree.ParseError):
        raise HltvError("invalid") from None
    if root.tag != "rss" or len(channels := root.findall("channel")) != 1:
        raise HltvError("invalid")
    channel = channels[0]
    if "hltv" not in (channel.findtext("title") or "").casefold():
        raise HltvError("invalid")
    entries: dict[tuple[int, int], Top20Entry] = {}
    for item in channel.findall("item")[:100]:
        title = _clean_text(item.findtext("title") or "", 180)
        url = (item.findtext("link") or "").strip()
        link = _ARTICLE_LINK.fullmatch(url)
        stamp = _parse_pubdate(item.findtext("pubDate"))
        parsed = parse_top20_title(title)
        if not (parsed and link and stamp is not None):
            continue
        year, player, rank = parsed
        entries.setdefault(
            (year, rank),
            Top20Entry(year, rank, int(link[1]), player, title, url.rstrip("/"), stamp),
        )
    return tuple(sorted(entries.values(), key=lambda e: (-e.year, e.rank)))


def parse_top20_archive(html: bytes) -> tuple[Top20Entry, ...]:
    soup = BeautifulSoup(html, "html.parser")
    entries: dict[tuple[int, int], Top20Entry] = {}
    for anchor in soup.select('a[href*="/news/"]'):
        href = (anchor.get("href") or "").strip()
        if href.startswith(HLTV_ORIGIN):
            rel = href[len(HLTV_ORIGIN):]
            link_match = _ARCHIVE_HREF.fullmatch(rel)
            url = href.rstrip("/")
        else:
            link_match = _ARCHIVE_HREF.fullmatch(href)
            url = (HLTV_ORIGIN + href).rstrip("/") if link_match else ""
        if not link_match or not url:
            continue
        title_node = anchor.select_one(".newstext")
        raw_title = title_node.get_text(" ", strip=True) if title_node else anchor.get_text(" ", strip=True)
        raw_title = _TRAILING_DATE_COMMENTS.sub("", raw_title).strip()
        parsed = parse_top20_title(raw_title)
        if not parsed:
            continue
        year, player, rank = parsed
        date_node = anchor.select_one(".newsrecent")
        date_source = date_node.get_text(" ", strip=True) if date_node else anchor.get_text(" ", strip=True)
        date_hit = _YYYY_MM_DD.search(date_source)
        stamp = 0.0
        if date_hit:
            try:
                stamp = datetime.fromisoformat(date_hit[1]).replace(tzinfo=timezone.utc).timestamp()
            except ValueError:
                stamp = 0.0
        entries.setdefault(
            (year, rank),
            Top20Entry(year, rank, int(link_match[1]), player, _clean_text(raw_title, 180), url, stamp),
        )
    return tuple(sorted(entries.values(), key=lambda e: (-e.year, e.rank)))


def parse_top20_article(html: bytes) -> Top20Detail:
    soup = BeautifulSoup(html, "html.parser")
    lead_node = soup.select_one(".headertext")
    lead = _clean(lead_node.get_text(" ", strip=True), 500) if lead_node else ""
    reasons: list[str] = []
    bold_prediction = ""
    container = soup.select_one(".newstext-con")
    if container is not None:
        section = ""
        body_paras: list[str] = []
        for node in container.find_all(["h2", "h3", "p"]):
            text = _clean(node.get_text(" ", strip=True), 600)
            if not text:
                continue
            if node.name in ("h2", "h3"):
                low = text.casefold()
                if "why was" in low:
                    section = "reasons"
                elif "bold prediction" in low:
                    section = "bold"
                else:
                    section = "other"
                continue
            body_paras.append(text)
            if section == "reasons" and len(reasons) < 4:
                reasons.append(text)
            elif section == "bold" and not bold_prediction:
                bold_prediction = text
        if not reasons and body_paras:
            reasons = body_paras[:3]
    widget = soup.select_one(".newsdsl-tournament-stat-widget")
    highlights = _clean(widget.get_text(" ", strip=True), 600) if widget else ""
    return Top20Detail(
        lead=lead,
        reasons=tuple(reasons),
        bold_prediction=bold_prediction,
        highlights=highlights,
    )


def _clean_summary(text: str) -> str:
    cleaned = re.sub(r"\*\*([^*]+)\*\*", r"\1", text or "")
    cleaned = re.sub(r"^\s*[-*•]\s+", "", cleaned, flags=re.M)
    cleaned = re.sub(r"^\s*#{1,6}\s+", "", cleaned, flags=re.M)
    cleaned = re.sub(r"\[([^\]\n]+)\]\(https?://[^\s)]+\)", r"\1", cleaned)
    cleaned = re.sub(r"https?://\S+", "", cleaned)
    cleaned = re.sub(r"\[CQ:", "［CQ:", cleaned, flags=re.I)
    lines = [" ".join(line.split()) for line in cleaned.splitlines() if line.strip()]
    return "\n".join(lines)[:900].strip()


class CsTop20Service:
    def __init__(self, settings, db, *, source, llm_getter=None, rss_transport=None, clock=time.time):
        self.settings = settings
        self.db = db
        self.source = source
        self.llm_getter = llm_getter
        self.rss_transport = rss_transport
        self.clock = clock
        self.lock = asyncio.Lock()
        self.db.execute_script(SCHEMA + top20_posters.SCHEMA)

    def _enabled(self, conn) -> bool:
        return _read_state(conn, "features", "cs", getattr(self.settings, "cs_enabled", False)) is True

    def _allowed_groups(self, conn) -> set[int]:
        groups = _read_state(conn, "access", "groups", self.settings.group_ids)
        return {item for item in groups if _identifier(item)} if isinstance(groups, (list, tuple)) else set()

    def _subscribed_groups(self, conn) -> list[dict]:
        allowed = self._allowed_groups(conn)
        rows = conn.execute("SELECT group_id, created_at FROM cs_top20_subscriptions ORDER BY group_id").fetchall()
        return [dict(r) for r in rows if r["group_id"] in allowed]

    def subscribe(self, group_id: int, *, conn=None) -> bool:
        if not _identifier(group_id):
            raise ValueError("请填写有效的 QQ 群号。")
        with (nullcontext(conn) if conn is not None else self.db.transaction()) as conn:
            if group_id not in self._allowed_groups(conn):
                raise ValueError("群号不在允许名单中。")
            return bool(
                conn.execute(
                    "INSERT OR IGNORE INTO cs_top20_subscriptions VALUES(?,?)",
                    (group_id, self.clock()),
                ).rowcount
            )

    def unsubscribe(self, group_id: int, *, conn=None) -> bool:
        if not _identifier(group_id):
            raise ValueError("请填写有效的 QQ 群号。")
        with (nullcontext(conn) if conn is not None else self.db.transaction()) as conn:
            changed = conn.execute("DELETE FROM cs_top20_subscriptions WHERE group_id=?", (group_id,)).rowcount
            conn.execute(
                "UPDATE outbox SET status='cancelled' WHERE target_kind='group' AND target_id=? "
                "AND dedupe_key LIKE 'cs:top20:%' AND status='pending'",
                (group_id,),
            )
            return bool(changed)

    def subscribe_groups(self, group_ids) -> dict:
        unique_groups = list(dict.fromkeys(group_ids))
        if not unique_groups or not all(_identifier(gid) for gid in unique_groups):
            raise ValueError("请填写有效的 QQ 群号。")
        now = self.clock()
        with self.db.transaction() as conn:
            allowed = self._allowed_groups(conn)
            if any(gid not in allowed for gid in unique_groups):
                raise ValueError("群号不在允许名单中。")
            added = 0
            existing = 0
            for gid in unique_groups:
                if conn.execute(
                    "INSERT OR IGNORE INTO cs_top20_subscriptions VALUES(?,?)",
                    (gid, now),
                ).rowcount:
                    added += 1
                else:
                    existing += 1
            return {"added": added, "existing": existing, "groups": unique_groups}

    def unsubscribe_groups(self, group_ids) -> dict:
        unique_groups = list(dict.fromkeys(group_ids))
        if not unique_groups or not all(_identifier(gid) for gid in unique_groups):
            raise ValueError("请填写有效的 QQ 群号。")
        with self.db.transaction() as conn:
            removed = 0
            missing = 0
            for gid in unique_groups:
                changed = conn.execute("DELETE FROM cs_top20_subscriptions WHERE group_id=?", (gid,)).rowcount
                conn.execute(
                    "UPDATE outbox SET status='cancelled' WHERE target_kind='group' AND target_id=? "
                    "AND dedupe_key LIKE 'cs:top20:%' AND status='pending'",
                    (gid,),
                )
                if changed:
                    removed += 1
                else:
                    missing += 1
            return {"removed": removed, "missing": missing, "groups": unique_groups}

    def unsubscribe_group(self, group_id: int, conn=None) -> None:
        if conn is None:
            with self.db.transaction() as tx:
                self.unsubscribe_group(group_id, tx)
            return
        conn.execute("DELETE FROM cs_top20_subscriptions WHERE group_id=?", (group_id,))
        conn.execute(
            "UPDATE outbox SET status='cancelled' WHERE target_kind='group' AND target_id=? "
            "AND dedupe_key LIKE 'cs:top20:%' AND status='pending'",
            (group_id,),
        )

    def subscriptions(self, group_id: int | None = None) -> list[dict]:
        with closing(self.db.connect()) as conn:
            rows = self._subscribed_groups(conn)
        return [r for r in rows if group_id is None or r["group_id"] == group_id]

    def status(self) -> dict:
        with closing(self.db.connect()) as conn:
            subs = self._subscribed_groups(conn)
            meta = _read_state(conn, "cs", "top20_polling", {})
            enabled = self._enabled(conn)
            latest_row = conn.execute("SELECT MAX(year) AS y FROM cs_top20_entries").fetchone()
            latest_year = latest_row["y"] if latest_row and latest_row["y"] is not None else None
            count = 0
            if latest_year is not None:
                count = conn.execute(
                    "SELECT COUNT(*) FROM cs_top20_entries WHERE year=?",
                    (latest_year,),
                ).fetchone()[0]
        state = "disabled" if not enabled else "idle" if not subs else meta.get("state", "awaiting_first_poll")
        return {
            "state": state,
            "subscriptions": len(subs),
            "latest_year": latest_year,
            "published_count": count,
            "last_success_at": meta.get("last_success_at"),
            "retry_at": meta.get("retry_at"),
        }

    def delivery_allowed(self, row) -> bool:
        try:
            if row["message_format"]=="image":
                return top20_posters.asset(self,row) is not None
            if row["target_kind"] != "group" or row["message_format"] != "text":
                return False
            match = _DEDUPE_RE.fullmatch(row["dedupe_key"])
            if match is None:
                return False
            year, rank, group_id = int(match[1]), int(match[2]), int(match[3])
            if group_id != row["target_id"]:
                return False
            with closing(self.db.connect()) as conn:
                if not self._enabled(conn) or group_id not in self._allowed_groups(conn):
                    return False
                sub = conn.execute(
                    "SELECT 1 FROM cs_top20_subscriptions WHERE group_id=?",
                    (group_id,),
                ).fetchone()
                if not sub:
                    return False
                saved = conn.execute(
                    "SELECT body FROM cs_top20_deliveries WHERE year=? AND rank=? AND group_id=?",
                    (year, rank, group_id),
                ).fetchone()
                return bool(saved and saved["body"] == row["body"])
        except (KeyError, TypeError, ValueError):
            return False

    async def _fetch_rss(self) -> tuple[Top20Entry, ...]:
        try:
            async with asyncio.timeout(10), httpx.AsyncClient(
                transport=self.rss_transport,
                timeout=8,
                follow_redirects=False,
                trust_env=False,
                headers={"Accept": "application/rss+xml, application/xml, text/xml", "Accept-Encoding": "identity"},
            ) as client, client.stream("GET", HLTV_RSS_URL) as response:
                if response.status_code in (401, 403) or response.headers.get("cf-mitigated", "").casefold() == "challenge":
                    raise HltvError("blocked", retry_after=1800)
                if response.status_code in (429, 503):
                    raise HltvError("rate_limited", retry_after=120)
                kind = response.headers.get("content-type", "").partition(";")[0].strip().casefold()
                encoding = response.headers.get("content-encoding", "identity").strip().casefold()
                if response.status_code != 200 or kind not in _ACCEPTED_TYPES or encoding != "identity":
                    raise HltvError("invalid")
                payload = bytearray()
                async for chunk in response.aiter_bytes(8192):
                    if len(payload) + len(chunk) > _MAX_RSS_BYTES:
                        raise HltvError("invalid")
                    payload.extend(chunk)
        except HltvError:
            raise
        except (TimeoutError, httpx.HTTPError, OSError):
            raise HltvError("network") from None
        return parse_top20_rss(bytes(payload))

    async def _fetch_detail(self, entry: Top20Entry) -> Top20Detail:
        try:
            html = await self.source.fetch(entry.url)
            return await asyncio.to_thread(parse_top20_article, html)
        except (HltvError, ValueError, TypeError) as exc:
            _LOG.warning("Top 20 article fetch failed for %s: %s", entry.url, exc)
            return Top20Detail()

    async def _format_broadcast(self, entry: Top20Entry, detail: Top20Detail) -> tuple[str, str]:
        fallback_parts = []
        if detail.lead:
            fallback_parts.append(detail.lead)
        elif entry.title:
            fallback_parts.append(entry.title)
        if detail.bold_prediction:
            fallback_parts.append("明日之星推荐（Bold Prediction）：" + detail.bold_prediction[:220])
        summary_body = "\n".join(fallback_parts)

        llm = self.llm_getter() if callable(self.llm_getter) else self.llm_getter
        if llm is not None and (detail.lead or detail.reasons or detail.bold_prediction or detail.highlights):
            material = {
                "year": entry.year,
                "rank": entry.rank,
                "player": entry.player,
                "lead": detail.lead,
                "reasons": list(detail.reasons),
                "bold_prediction": detail.bold_prediction,
                "highlights": detail.highlights,
            }
            try:
                async with asyncio.timeout(45):
                    raw = await bind(llm, "cs.top20").complete(
                        [
                            {"role": "system", "content": _SUMMARY_PROMPT},
                            {"role": "user", "content": json.dumps(material, ensure_ascii=False)},
                        ],
                        max_tokens=700,
                        temperature=0.3,
                    )
                cleaned = _clean_summary(raw)
                if cleaned:
                    summary_body = cleaned
            except (LLMUnavailable, TimeoutError, RuntimeError, ValueError, TypeError) as exc:
                _LOG.warning("Top 20 summary generation fallback for #%s %s: %s", entry.rank, entry.player, type(exc).__name__)

        header = f"🏆 HLTV {entry.year} 年度 TOP 20 · 第 {entry.rank} 名：{entry.player}"
        body = f"{header}\n\n{summary_body}\n\n原文：{entry.url}" if summary_body else f"{header}\n\n原文：{entry.url}"
        return summary_body, body

    def _save_entries(self, entries: tuple[Top20Entry, ...], now: float) -> None:
        if not entries:
            return
        with self.db.transaction() as conn:
            for e in entries:
                conn.execute(
                    "INSERT INTO cs_top20_entries(year,rank,article_id,player,title,url,published_at,summary,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(year,rank) DO UPDATE SET "
                    "published_at=CASE WHEN cs_top20_entries.published_at<=0 AND excluded.published_at>0 THEN excluded.published_at ELSE cs_top20_entries.published_at END",
                    (e.year, e.rank, e.article_id, e.player, e.title, e.url, e.published_at, "", now),
                )

    async def tick(self) -> str:
        async with self.lock:
            now = self.clock()
            with closing(self.db.connect()) as conn:
                if not self._enabled(conn):
                    return "disabled"
                subs = self._subscribed_groups(conn)
                if not subs:
                    return "idle"
                meta = _read_state(conn, "cs", "top20_polling", {})
            if meta.get("retry_at", 0) > now or meta.get("last_poll_at", 0) + POLL_SECONDS > now:
                return "waiting"
            try:
                entries = await self._fetch_rss()
            except HltvError as exc:
                delay = exc.retry_after or {"blocked": 1800, "rate_limited": 120, "invalid": 300, "network": 90}.get(exc.code, 120)
                with self.db.transaction() as conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO state VALUES('cs','top20_polling',?)",
                        (json.dumps({**meta, "state": exc.code, "last_poll_at": now, "retry_at": now + delay}),),
                    )
                return exc.code

            self._save_entries(entries, now)
            delivered = 0
            for entry in entries:
                if now - entry.published_at > FRESH_WINDOW_SECONDS:
                    continue
                with closing(self.db.connect()) as conn:
                    if not self._enabled(conn):
                        return "disabled"
                    current_subs = self._subscribed_groups(conn)
                    targets = {}
                    for sub in current_subs:
                        gid = sub["group_id"]
                        if entry.published_at < sub["created_at"] - SUBSCRIBE_GRACE_SECONDS:
                            continue
                        done = conn.execute(
                            "SELECT 1 FROM cs_top20_deliveries WHERE year=? AND rank=? AND group_id=?",
                            (entry.year, entry.rank, gid),
                        ).fetchone()
                        if not done:
                            targets[gid] = sub["created_at"]
                    revision = pins.current()
                    if revision is None:
                        revision = pins.freeze(conn, self.settings.bot_qq)
                if not targets:
                    continue
                detail = await self._fetch_detail(entry)
                with closing(self.db.connect()) as conn:
                    if not self._enabled(conn):
                        return "disabled"
                    if not any(targets.get(s["group_id"]) == s["created_at"] for s in self._subscribed_groups(conn)):
                        continue
                with pins.pinned(revision):
                    summary_body, body = await self._format_broadcast(entry, detail)
                with self.db.transaction() as conn:
                    if not self._enabled(conn):
                        return "disabled"
                    conn.execute(
                        "UPDATE cs_top20_entries SET summary=? WHERE year=? AND rank=? AND summary=''",
                        (summary_body, entry.year, entry.rank),
                    )
                    allowed = self._allowed_groups(conn)
                    for gid in targets:
                        if gid not in allowed:
                            continue
                        active_sub = conn.execute(
                            "SELECT 1 FROM cs_top20_subscriptions WHERE group_id=? AND created_at=?",
                            (gid, targets[gid]),
                        ).fetchone()
                        if not active_sub:
                            continue
                        inserted = conn.execute(
                            "INSERT OR IGNORE INTO cs_top20_deliveries VALUES(?,?,?,?,?)",
                            (entry.year, entry.rank, gid, body, now),
                        ).rowcount
                        if inserted:
                            self.db.enqueue(
                                f"cs:top20:{entry.year}:{entry.rank}:group:{gid}",
                                "group",
                                gid,
                                body,
                                now + DELIVERY_SECONDS,
                                conn,
                            )
                            top20_posters.schedule(conn, entry.year, entry.rank, gid, now,
                                                   bot=self.settings.bot_qq, revision=revision)
                            delivered += 1

            with self.db.transaction() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO state VALUES('cs','top20_polling',?)",
                    (json.dumps({"state": "ready", "last_poll_at": now, "last_success_at": now, "retry_at": 0}),),
                )
            return "delivered" if delivered else "ok"

    def _default_board_year(self, conn) -> int:
        tz = ZoneInfo(getattr(self.settings, "timezone", "Asia/Hong_Kong"))
        now_dt = datetime.fromtimestamp(self.clock(), tz)
        if now_dt.month == 12:
            return now_dt.year
        has_current = conn.execute("SELECT 1 FROM cs_top20_entries WHERE year=? LIMIT 1", (now_dt.year,)).fetchone()
        return now_dt.year if has_current else now_dt.year - 1

    async def board(self, year: int | None = None) -> str:
        now = self.clock()
        tz = ZoneInfo(getattr(self.settings, "timezone", "Asia/Hong_Kong"))
        now_dt = datetime.fromtimestamp(now, tz)
        with closing(self.db.connect()) as conn:
            target_year = year if year is not None else self._default_board_year(conn)
            rows = conn.execute(
                "SELECT year, rank, article_id, player, title, url, published_at FROM cs_top20_entries "
                "WHERE year=? ORDER BY rank ASC",
                (target_year,),
            ).fetchall()
            cache_meta = _read_state(conn, "cs", f"top20_board_refresh:{target_year}", {})

        need_refresh = len(rows) < 20 and cache_meta.get("at", 0) + BOARD_CACHE_SECONDS <= now
        if need_refresh:
            discovered: dict[tuple[int, int], Top20Entry] = {}
            try:
                for item in await self._fetch_rss():
                    if item.year == target_year:
                        discovered[(item.year, item.rank)] = item
            except HltvError:
                pass
            archive_urls = [f"{HLTV_ORIGIN}/news/archive/{target_year}/december"]
            if target_year + 1 <= now_dt.year or (target_year == now_dt.year and now_dt.month == 12):
                archive_urls.append(f"{HLTV_ORIGIN}/news/archive/{target_year + 1}/january")
            for url in archive_urls:
                try:
                    html = await self.source.fetch(url)
                    for item in await asyncio.to_thread(parse_top20_archive, html):
                        if item.year == target_year:
                            discovered.setdefault((item.year, item.rank), item)
                except HltvError:
                    continue
            if discovered:
                self._save_entries(tuple(discovered.values()), now)
            with self.db.transaction() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO state VALUES('cs',?,?)",
                    (f"top20_board_refresh:{target_year}", json.dumps({"at": now})),
                )
                rows = conn.execute(
                    "SELECT year, rank, article_id, player, title, url, published_at FROM cs_top20_entries "
                    "WHERE year=? ORDER BY rank ASC",
                    (target_year,),
                ).fetchall()

        if not rows:
            return f"HLTV {target_year} 年度 TOP 20 暂未开始公布。\n{HLTV_ORIGIN}/news"

        lines = [f"🏆 HLTV {target_year} 年度 TOP 20（已公布 {len(rows)}/20）", ""]
        for r in rows:
            lines.append(f"#{r['rank']}  {r['player']}")
        # Highest honor (smallest rank number) is the latest revealed highlight.
        latest = min(rows, key=lambda r: r["rank"])
        lines.extend(["", f"最新公布：#{latest['rank']} {latest['player']}", f"原文：{latest['url']}"])
        return "\n".join(lines)
