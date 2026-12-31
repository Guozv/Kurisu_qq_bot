from __future__ import annotations

import hashlib
import json
import asyncio
import logging
from contextlib import nullcontext
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import httpx

from packages.core.config import Settings
from packages.core.db import Database
from .board import SCHEMA as BOARD_SCHEMA
from .intros import GameIntros
from .catalog import SteamRateLimitWait, retry_after_seconds
from .pricing import classify_price, money, price_cents
from .queries import SteamQueries, format_game

SCHEMA = """
CREATE TABLE IF NOT EXISTS steam_prices (
    game_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    slug TEXT NOT NULL,
    popularity INTEGER NOT NULL,
    country TEXT NOT NULL,
    currency TEXT NOT NULL,
    price INTEGER NOT NULL,
    regular INTEGER NOT NULL,
    discount INTEGER NOT NULL,
    historical_low INTEGER,
    status TEXT NOT NULL,
    url TEXT NOT NULL,
    expiry REAL,
    checked_at REAL NOT NULL,
    active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS steam_price_changes (
    id INTEGER PRIMARY KEY,
    game_id TEXT NOT NULL,
    country TEXT NOT NULL,
    currency TEXT NOT NULL,
    price INTEGER NOT NULL,
    historical_low INTEGER,
    observed_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS steam_alerts (
    game_id TEXT NOT NULL,
    country TEXT NOT NULL,
    currency TEXT NOT NULL,
    price INTEGER NOT NULL,
    observed_at REAL NOT NULL,
    PRIMARY KEY (game_id, country, currency, price)
);
CREATE TABLE IF NOT EXISTS steam_subscriptions (
    target_kind TEXT NOT NULL CHECK (target_kind IN ('private', 'group')),
    target_id INTEGER NOT NULL CHECK (target_id > 0),
    PRIMARY KEY (target_kind, target_id)
);
CREATE TABLE IF NOT EXISTS steam_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def format_deal(row: dict[str, Any]) -> str:
    label = {
        "new_low": "新史低",
        "historical_low": "史低",
        "unknown": "历史数据不足",
        "discount": "折扣",
    }[row["status"]]
    return (
        f"{row['title']}｜{label}\n"
        f"{row.get('intro') or '简介暂未取得，稍后补充。'}\n"
        f"{money(row['price'])}（原价 {money(row['regular'])}，优惠 {row['discount']}%）\n"
        f"Steam 国区历史低价：{money(row['historical_low'])}\n"
        f"{row['url']}"
    )


class SteamService:
    def __init__(self, settings: Settings, db: Database, client: httpx.AsyncClient | None = None, *, intros=None):
        self.settings = settings
        self.db = db
        self.client = client
        self.db.execute_script(SCHEMA + BOARD_SCHEMA)
        self.intros = intros or GameIntros(settings, db)
        self.queries = SteamQueries(settings, db, self.intros, client)
        if isinstance(self.intros, GameIntros):
            self.intros.request_gate = self.queries.catalog.http_slot
            self.intros.response_observer = self.queries.catalog.record_rate_limit

    def _key(self) -> str:
        key = self.settings.itad_api_key
        return key.get_secret_value() if hasattr(key, "get_secret_value") else str(key or "")

    async def _request(self, client: httpx.AsyncClient, method: str, path: str, **kwargs):
        url = f"https://api.isthereanydeal.com{path}"
        kwargs.setdefault("timeout", 30)
        for attempt in range(3):
            try:
                async with self.queries.catalog.http_slot(url=url, lease_seconds=35), asyncio.timeout(32):
                    response = await client.request(
                        method, url,
                        headers={"ITAD-API-Key": self._key(), "User-Agent": "myllm-qqbot/0.1", "Accept": "application/json"},
                        **kwargs,
                    )
                    if response.status_code == 429:
                        self.queries.catalog.record_rate_limit(response)
                        raise SteamRateLimitWait(path)
                response.raise_for_status()
                data = response.json()
                if not isinstance(data, list):
                    raise ValueError("Invalid ITAD list response")
                return data
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                logging.getLogger("steam").warning("ITAD HTTP failure endpoint=%s status=%s attempt=%s", path, status, attempt + 1)
                if attempt == 2 or (status != 408 and status < 500):
                    raise
                delay = retry_after_seconds(exc.response, default=2 ** attempt)
                if delay > 5:
                    raise
                await asyncio.sleep(max(0.2, delay))

    async def tick(self, now: datetime | None = None) -> str:
        if not self.db.get_state("features", "steam", self.settings.steam_enabled):
            return "disabled"
        if not self.settings.owner_qq or not self._key():
            return "awaiting_configuration"
        if self.settings.steam_country != "CN" or self.settings.steam_currency != "CNY":
            raise ValueError("Steam monitor requires country CN and currency CNY")
        now = now or datetime.now(UTC)
        if now.tzinfo is None:
            raise ValueError("Steam monitoring clock must be timezone-aware")
        with self.db.transaction() as conn:
            row = conn.execute("SELECT value FROM steam_meta WHERE key='last_refresh'").fetchone()
        last_refresh = float(row["value"]) if row else None
        refresh_due = (
            last_refresh is None
            or now.timestamp() < last_refresh
            or now.timestamp() - last_refresh >= self.settings.steam_poll_seconds
        )
        if refresh_due:
            try:
                if self.client is not None:
                    await self._refresh(self.client, now)
                else:
                    async with httpx.AsyncClient(timeout=30.0, follow_redirects=False) as client:
                        await self._refresh(client, now)
            except SteamRateLimitWait:
                # The provider-wide cooldown is a deferred refresh, not a failed request.
                # Do not advance last_refresh or replace a validated snapshot.
                with self.db.transaction() as conn:
                    self._daily_digest(conn, now)
                return "rate_limited"
            except Exception:
                # A failed hourly refresh must not postpone the scheduled digest
                # if a still-fresh, previously validated snapshot is available.
                # Reraise so the worker continues to report the actual failure.
                with self.db.transaction() as conn:
                    self._daily_digest(conn, now)
                raise
        else:
            await self.intros.ensure(self.cached(self.settings.steam_popular_limit, now=now),
                                     client=self.client, now=now.timestamp())
            with self.db.transaction() as conn:
                self._daily_digest(conn, now)
        return "ok"

    async def _refresh(self, client: httpx.AsyncClient, now: datetime):
        ranked = await self._request(
            client,
            "GET",
            "/stats/most-popular/v1",
            params={"limit": min(self.settings.steam_popular_limit, 500), "offset": 0},
        )
        games = {
            game["id"]: game
            for game in ranked
            if isinstance(game, dict)
            and game.get("type") == "game"
            and isinstance(game.get("id"), str)
            and isinstance(game.get("title"), str)
        }
        # Successful emptiness is valid and invalidates old cache, but never
        # manufacture a digest or a historical comparison from missing records.
        records: dict[str, tuple[dict, int | None]] = {}
        ids = list(games)
        for offset in range(0, len(ids), 200):
            batch = ids[offset : offset + 200]
            params = {"country": "CN", "shops": "61"}
            prices = await self._request(
                client,
                "POST",
                "/games/prices/v3",
                params={**params, "vouchers": "false", "deals": "false"},
                json=batch,
            )
            lows = await self._request(
                client, "POST", "/games/storelow/v2", params=params, json=batch
            )
            low_map: dict[str, int | None] = {}
            for entry in lows:
                if not isinstance(entry, dict) or entry.get("id") not in games:
                    continue
                values = [
                    value
                    for low in entry.get("lows", [])
                    if low.get("shop", {}).get("id") == 61
                    and (value := price_cents(low.get("price"))) is not None
                ]
                low_map[entry["id"]] = min(values) if values else None
            for entry in prices:
                if not isinstance(entry, dict) or entry.get("id") not in games:
                    continue
                offers = []
                for deal in entry.get("deals", []):
                    if deal.get("shop", {}).get("id") != 61 or deal.get("voucher"):
                        continue
                    price = price_cents(deal.get("price"))
                    regular = price_cents(deal.get("regular"))
                    if price is None or regular is None or regular < price:
                        continue
                    url = deal.get("url", "")
                    parsed = urlparse(url)
                    if parsed.scheme != "https" or not parsed.netloc:
                        continue
                    expiry = None
                    if deal.get("expiry"):
                        try:
                            expiry = datetime.fromisoformat(deal["expiry"]).timestamp()
                        except (TypeError, ValueError):
                            continue
                        if expiry <= now.timestamp():
                            continue
                    discount = deal.get("cut", 0)
                    if isinstance(discount, bool) or not isinstance(discount, int) or not 0 <= discount <= 100:
                        continue
                    offers.append(
                        {"price": price, "regular": regular, "discount": discount, "url": url, "expiry": expiry}
                    )
                if offers:
                    records[entry["id"]] = (min(offers, key=lambda x: x["price"]), low_map.get(entry["id"]))
        with self.db.transaction() as conn:
            previous = {row["game_id"]: row["historical_low"] for row in conn.execute(
                "SELECT game_id,historical_low FROM steam_prices WHERE country='CN' AND currency='CNY'"
            )}
        descriptions = [{"game_id": identifier, "title": games[identifier]["title"], "url": offer["url"]}
                        for identifier, (offer, _) in records.items()
                        if offer["discount"] >= self.settings.steam_min_discount
                        or offer["discount"] > 0 and previous.get(identifier) is not None and offer["price"] < previous[identifier]]
        await self.intros.ensure(descriptions, client=client, now=now.timestamp())
        self._save(games, records, now)
        logging.getLogger("steam").info(
            "Steam poll completed ranked=%d priced=%d checked_at=%s",
            len(games), len(records), now.isoformat(),
        )

    def _save(self, games: dict, records: dict, now: datetime):
        ts = now.timestamp()
        new_records = []
        with self.db.transaction() as conn:
            conn.execute("UPDATE steam_prices SET active=0")
            for game_id, (offer, provider_low) in records.items():
                old = conn.execute("SELECT * FROM steam_prices WHERE game_id=?", (game_id,)).fetchone()
                prior = dict(old) if old else None
                same_region = prior and prior["country"] == "CN" and prior["currency"] == "CNY"
                previous_low = prior["historical_low"] if same_region else None
                status, low = classify_price(offer["price"], previous_low, provider_low, bootstrap=not same_region)
                if same_region and prior["status"] == "new_low" and prior["price"] == offer["price"] and status == "historical_low":
                    status = "new_low"
                row = {
                    **offer,
                    "game_id": game_id,
                    "title": games[game_id]["title"],
                    "slug": games[game_id].get("slug", ""),
                    "popularity": int(games[game_id].get("position", 999999)),
                    "country": "CN",
                    "currency": "CNY",
                    "historical_low": low,
                    "status": status,
                    "checked_at": ts,
                }
                if not same_region or prior["price"] != offer["price"] or previous_low != low:
                    conn.execute(
                        "INSERT INTO steam_price_changes(game_id,country,currency,price,historical_low,observed_at) VALUES(?,?,?,?,?,?)",
                        (game_id, "CN", "CNY", row["price"], low, ts),
                    )
                conn.execute(
                    """INSERT INTO steam_prices(game_id,title,slug,popularity,country,currency,price,regular,discount,historical_low,status,url,expiry,checked_at,active)
                    VALUES(:game_id,:title,:slug,:popularity,:country,:currency,:price,:regular,:discount,:historical_low,:status,:url,:expiry,:checked_at,1)
                    ON CONFLICT(game_id) DO UPDATE SET title=excluded.title,slug=excluded.slug,popularity=excluded.popularity,
                    country=excluded.country,currency=excluded.currency,price=excluded.price,regular=excluded.regular,
                    discount=excluded.discount,historical_low=excluded.historical_low,status=excluded.status,url=excluded.url,
                    expiry=excluded.expiry,checked_at=excluded.checked_at,active=1""",
                    row,
                )
                if status == "new_low" and row["discount"] > 0:
                    inserted = conn.execute(
                        "INSERT OR IGNORE INTO steam_alerts VALUES(?,?,?,?,?)",
                        (game_id, "CN", "CNY", row["price"], ts),
                    ).rowcount
                    if inserted:
                        new_records.append(row)
            if new_records and self.settings.steam_auto_push:
                new_records.sort(key=lambda x: (x["popularity"], -x["discount"]))
                digest = hashlib.sha256(
                    json.dumps(sorted((r["game_id"], r["price"]) for r in new_records)).encode()
                ).hexdigest()[:24]
                self._enqueue_deals(conn, f"steam:new:{digest}", "Steam 国区新史低",
                                    self.intros.attach(new_records, conn), ts + 86400,
                                    targets=self._targets(conn))
            conn.execute(
                "INSERT INTO steam_meta VALUES('last_refresh',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(ts),),
            )
            self._daily_digest(conn, now)

    def _daily_digest(self, conn, now: datetime):
        if not self.settings.steam_auto_push:
            return
        local = now.astimezone(ZoneInfo(self.settings.timezone))
        day = local.date().isoformat()
        sent = conn.execute("SELECT value FROM steam_meta WHERE key='digest_day'").fetchone()
        if local.hour < self.settings.steam_digest_hour or (sent and sent["value"] == day):
            return
        selected = self._cached(conn, now, self.settings.steam_digest_limit)
        if not selected:
            return
        self._enqueue_deals(conn, f"steam:digest:{day}", f"Steam 国区折扣精选 {day}", selected,
                            now.timestamp() + 86400)
        conn.execute(
            "INSERT INTO steam_meta VALUES('digest_day',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (day,),
        )

    def _enqueue_deals(self, conn, prefix, title, rows, expires_at, *, targets=None):
        source = "价格数据来自 IsThereAnyDeal https://isthereanydeal.com/\n游戏介绍依据 Steam 商店或 ITAD 资料。"
        recipients = self._targets(conn) if targets is None else targets
        for kind, target_id in recipients:
            key = f"{prefix}:{kind}:{target_id}"
            if kind == "group":
                batches = [rows[offset:offset + 40] for offset in range(0, len(rows), 40)]
                for index, batch in enumerate(batches):
                    part = f"（{index + 1}/{len(batches)}）" if len(batches) > 1 else ""
                    payload = json.dumps({"title": title + part + "\n" + source,
                                          "nodes": [format_deal(row) for row in batch]}, ensure_ascii=False)
                    part_key = key if len(batches) == 1 else f"{key}:part:{index}"
                    self.db.enqueue(part_key, kind, target_id, payload, expires_at, conn,
                                    message_format="forward")
            else:
                body = title + "\n\n" + "\n\n".join(format_deal(row) for row in rows) + "\n\n" + source
                self.db.enqueue(key, kind, target_id, body, expires_at, conn)

    async def prepare_query(self, query=""):
        rows = self.cached(query=query)
        await self.intros.ensure(rows, client=self.client)
        return self.intros.attach(rows)

    def enqueue_group_query(self, group_id, request_id, rows):
        with self.db.transaction() as conn:
            self._enqueue_deals(conn, f"steam:query:{request_id}", "Steam 国区折扣查询", rows,
                                datetime.now(UTC).timestamp() + 600, targets=[("group", group_id)])

    def enqueue_query_result(self, group_id, request_id, result):
        title = result.title
        if result.pages > 1:
            title += f"（第{result.page}/{result.pages}页）"
        title += "\n现价与资料来自 Steam 国区商店，历史价来自 IsThereAnyDeal 的 Steam 单店记录。"
        if result.notices:
            title += "\n" + "\n".join(result.notices)
        payload = {"title": title, "nodes": [format_game(game, self.settings.timezone) for game in result.games]}
        self.db.enqueue(f"steam:query:{request_id}:group:{group_id}", "group", group_id,
                        json.dumps(payload, ensure_ascii=False), datetime.now(UTC).timestamp() + 600,
                        message_format="forward")

    def _targets(self, conn) -> list[tuple[str, int]]:
        targets = {(row["target_kind"], row["target_id"]) for row in conn.execute("SELECT * FROM steam_subscriptions")}
        if self.settings.owner_qq:
            targets.add(("private", self.settings.owner_qq))
        return sorted(targets)

    def subscriptions(self) -> list[dict]:
        with self.db.transaction() as conn:
            return [dict(row) for row in conn.execute("SELECT * FROM steam_subscriptions ORDER BY target_kind,target_id")]

    def subscribe(self, target_kind: str, target_id: int, *, conn=None):
        if target_kind not in {"private", "group"} or target_id <= 0:
            raise ValueError("Invalid QQ notification target")
        if target_kind == "private" and target_id != self.settings.owner_qq:
            raise ValueError("Private subscription is restricted to the owner")
        with (nullcontext(conn) if conn is not None else self.db.transaction()) as conn:
            conn.execute("INSERT OR IGNORE INTO steam_subscriptions VALUES(?,?)", (target_kind, target_id))

    def unsubscribe(self, target_kind: str, target_id: int, *, conn=None):
        with (nullcontext(conn) if conn is not None else self.db.transaction()) as conn:
            conn.execute("DELETE FROM steam_subscriptions WHERE target_kind=? AND target_id=?", (target_kind, target_id))
            if target_kind == "group":
                conn.execute(
                    "UPDATE outbox SET status='cancelled' WHERE status='pending' AND target_kind='group' "
                    "AND target_id=? AND (dedupe_key GLOB 'steam:digest:*' OR dedupe_key GLOB 'steam:new:*')",
                    (target_id,),
                )

    def _cached(self, conn, now: datetime, limit: int, query: str = "") -> list[dict]:
        rows = conn.execute(
            """SELECT * FROM steam_prices WHERE active=1 AND country='CN' AND currency='CNY'
            AND checked_at>=? AND (expiry IS NULL OR expiry>?) AND discount>=?
            ORDER BY CASE status WHEN 'new_low' THEN 0 WHEN 'historical_low' THEN 1 ELSE 2 END,
            discount DESC,popularity ASC""",
            (now.timestamp() - max(7200, self.settings.steam_poll_seconds * 2), now.timestamp(), self.settings.steam_min_discount),
        )
        folded = query.casefold().strip()
        selected = [dict(row) for row in rows if not folded or folded in row["title"].casefold() or folded == row["game_id"]][:limit]
        return self.intros.attach(selected, conn)

    def cached(self, limit: int = 10, query: str = "", now: datetime | None = None) -> list[dict]:
        with self.db.transaction() as conn:
            return self._cached(conn, now or datetime.now(UTC), limit, query)

    def query_text(self, query: str = "", *, rows=None) -> str:
        rows = self.cached(query=query) if rows is None else rows
        if not rows:
            return "暂无符合条件的最新折扣数据。请检查 Steam 功能配置或稍后再试。"
        return "\n\n".join(format_deal(row) for row in rows) + "\n\n数据来源：IsThereAnyDeal https://isthereanydeal.com/"
