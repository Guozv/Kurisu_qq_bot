"""Scoped game lookups and reproducible Steam recommendations."""
from __future__ import annotations

import asyncio
import json
import math
import re
import time
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from decimal import Decimal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from packages.core.chat import ConversationScope
from packages.core.reply_blacklist import GroupReplyBlacklist

from .catalog import SteamCatalog, SteamDataError
from .intros import _appid, _clean
from .pricing import classify_price, money

GENRES = {"动作": "1", "action": "1", "策略": "2", "strategy": "2",
          "rpg": "3", "角色扮演": "3", "休闲": "4", "casual": "4",
          "竞速": "9", "racing": "9", "体育": "18", "sports": "18",
          "独立": "23", "indie": "23", "冒险": "25", "adventure": "25",
          "模拟": "28", "simulation": "28"}
USAGE = ("#steam 史低 游戏名、AppID或Steam链接\n#steam 史低 — 当前史低精选\n"
         "#steam 优惠 — 好评折扣推荐\n#steam 新游 — 近30天已发售推荐\n"
         "筛选示例 #steam 优惠 预算100 类型RPG 单人 中文 页2\n"
         "优惠/史低每页最多16款，一张价格表；新游每页最多10款。\n"
         "#steam 优惠 50元以内 联机 按现价；#steam 史低 价格20-80\n"
         "#steam 详情 1、#steam 下一页、#steam 换一批、#steam 文字（本人10分钟内）。\n"
         "类型支持 动作、策略、RPG、休闲、竞速、体育、独立、冒险、模拟。\n"
         "旧用法 #steam 游戏名、#steam 查询 游戏名 可继续查价。")


@dataclass(frozen=True)
class SteamFilters:
    budget: int | None = None
    genre: str | None = None
    single: bool = False
    online: bool = False
    chinese: bool = False
    minimum: int = 0
    order: str = "price"


@dataclass(frozen=True)
class SteamQuery:
    scope: ConversationScope
    user_id: int
    mode: str = "deals"
    selector: str = ""
    filters: SteamFilters = field(default_factory=SteamFilters)
    page: int = 1


@dataclass
class SteamResult:
    title: str
    games: list = field(default_factory=list)
    message: str = ""
    notices: list = field(default_factory=list)
    checked_at: float = 0
    page: int = 1
    pages: int = 1

    def text(self, timezone="Asia/Hong_Kong"):
        if not self.games:
            return self.message
        header = self.title
        if self.pages > 1:
            header += f"（第{self.page}/{self.pages}页）"
        parts = [header, *(format_game(game, timezone) for game in self.games)]
        if self.notices:
            parts.append("\n".join(self.notices))
        parts.append("现价与资料来自 Steam 国区商店，历史价来自 IsThereAnyDeal 的 Steam 单店记录。")
        return "\n\n".join(parts)


def parse_query(scope, user_id, argument):
    argument = argument.strip()
    if not argument:
        return SteamQuery(scope, user_id)
    parts = argument.split(maxsplit=1)
    head, tail = parts[0], parts[1].strip() if len(parts) == 2 else ""
    if head == "详情":
        if not re.fullmatch(r"[1-9]\d?", tail):
            raise ValueError("用法：#steam 详情 1")
        return SteamQuery(scope, user_id, "detail", tail)
    if head in {"下一页", "换一批", "文字"} and not tail:
        return SteamQuery(scope, user_id, {"下一页": "next", "换一批": "swap", "文字": "text"}[head])
    if head == "查询":
        return SteamQuery(scope, user_id, "lookup", tail) if tail else SteamQuery(scope, user_id)
    if head == "史低" and tail and not re.match(r"^(?:预算|价格|类型|单人|联机|中文|页|按现价|按热度|按折扣|\d+(?:\.\d+)?元以内)", tail):
        return SteamQuery(scope, user_id, "lookup", tail)
    if head not in {"史低", "优惠", "新游"}:
        return SteamQuery(scope, user_id, "lookup", argument)
    mode = {"史低": "low", "优惠": "deals", "新游": "new"}[head]
    values, page = {}, 1
    for token in tail.split():
        amount = r"(\d{1,6}(?:\.\d{1,2})?)"
        if match := re.fullmatch(amount + "元以内", token):
            values["budget"] = int(Decimal(match[1]) * 100)
        elif match := re.fullmatch("价格" + amount + "[-~至]" + amount, token):
            values["minimum"], values["budget"] = (int(Decimal(x) * 100) for x in match.groups())
            if values["minimum"] > values["budget"]:
                raise ValueError("最低价格不能超过最高价格。")
        elif token in {"按现价", "按热度", "按折扣"}:
            values["order"] = {"按现价": "price", "按热度": "rank", "按折扣": "discount"}[token]
        elif re.fullmatch(r"预算\d{1,6}(?:\.\d{1,2})?", token):
            values["budget"] = int(Decimal(token[2:]) * 100)
        elif token.startswith("类型") and token[2:].casefold() in GENRES:
            values["genre"] = GENRES[token[2:].casefold()]
        elif token in {"单人", "联机", "中文"}:
            values[{"单人": "single", "联机": "online", "中文": "chinese"}[token]] = True
        elif re.fullmatch(r"页(?:[1-9]|1[0-9]|20)", token):
            page = int(token[1:])
        else:
            raise ValueError("筛选条件无法识别。" + "\n" + USAGE)
    return SteamQuery(scope, user_id, mode, filters=SteamFilters(**values), page=page)


def selector_appid(selector):
    if re.fullmatch(r"[1-9][0-9]{0,9}", selector):
        return int(selector)
    if re.fullmatch(r"-?[0-9]+", selector):
        raise ValueError("请提供有效的 Steam AppID。")
    if "://" not in selector:
        return None
    try:
        url = urlsplit(selector)
        match = re.fullmatch(r"/(?:agecheck/)?app/([1-9][0-9]{0,9})(?:/[^\s]*)?", url.path)
        if (url.scheme not in {"https", "http"} or url.hostname != "store.steampowered.com"
                or url.username or url.password or url.port not in {None, 80, 443} or not match):
            raise ValueError
        return int(match[1])
    except ValueError:
        raise ValueError("请提供 Steam 游戏本体的商店链接或 AppID。") from None


def wilson(positive, total):
    if total <= 0:
        return 0.0
    p, z = positive / total, 1.96
    return ((p + z * z / (2 * total) - z * math.sqrt((p * (1 - p) + z * z / (4 * total)) / total))
            / (1 + z * z / total))


def recommendation_score(game, rank, count, mode, today, settings):
    quality = wilson(game["positive"], game["review_count"])
    popularity = 1 - (rank - 1) / max(1, count - 1)
    if mode == "new":
        age = (today - date.fromisoformat(game["release_date"])).days
        value = max(0, 1 - age / settings.steam_new_days)
    else:
        low, price = game["historical_low"], game["price"]
        if price == 0:
            closeness = float(low is not None)
        elif low is not None:
            closeness = min(1, low / price)
        else:
            closeness = 0
        value = (game["discount"] / 100 + closeness) / 2
    weights = (settings.steam_quality_weight, settings.steam_popularity_weight, settings.steam_value_weight)
    if sum(weights) <= 0:
        raise ValueError("Steam 推荐排序权重之和必须大于0。")
    return sum(weight * component for weight, component in zip(weights, (quality, popularity, value), strict=True)) / sum(weights)


def format_game(game, timezone="Asia/Hong_Kong"):
    labels = {"new_low": "新史低", "historical_low": "史低", "discount": "高于史低",
              "unknown": "历史数据不足", "free": "免费游戏"}
    label = "国区暂无报价" if game["price"] is None else labels[game["status"]]
    title = f"{game['title']}｜{label}"
    if game.get("early_access"):
        title += "｜抢先体验"
    lines = [title, game.get("intro") or "简介暂未取得。"]
    features = [label for key, label in (("single", "单人"), ("online", "在线联机"), ("chinese", "简体中文")) if game.get(key)]
    descriptions = game.get("genres", [])[:3] + features
    if descriptions:
        lines.append("类型与支持 " + "、".join(descriptions))
    if game["price"] is None:
        lines.append("当前国区暂无可确认的购买报价。")
    elif game.get("free"):
        lines.append("当前免费")
    else:
        sale = f"优惠 {game['discount']}%" if game["discount"] else "当前未打折"
        lines.append(f"现价 {money(game['price'])}｜原价 {money(game['regular'])}｜{sale}")
    if not game.get("free"):
        low = game["historical_low"]
        lines.append("Steam 国区史低 " + money(low))
        stamp = game.get("historical_low_at")
        if stamp:
            lines.append("史低记录日期 " + datetime.fromisoformat(stamp).astimezone(ZoneInfo(timezone)).strftime("%Y-%m-%d"))
        if low is not None and game["price"] is not None:
            difference = max(0, game["price"] - low)
            suffix = f"（+{difference / low:.1%}）" if low else ""
            lines.append(f"距史低 {money(difference)}{suffix}")
    if game.get("review_count"):
        source = game.get("review_source", "Steam")
        lines.append(f"Steam 好评 {game['positive'] / game['review_count']:.0%}｜{game['review_count']:,}条评价（{source}）")
    if game.get("release_date"):
        lines.append("商店发行日期 " + game["release_date"])
    if game.get("reason"):
        lines.append("推荐依据 " + game["reason"])
    lines.append("价格更新 " + datetime.fromtimestamp(game["checked_at"], ZoneInfo(timezone)).strftime("%m-%d %H:%M"))
    lines.append(f"https://store.steampowered.com/app/{game['appid']}/")
    if game.get("itad_url"):
        lines.append(game["itad_url"])
    return "\n".join(lines)


class SteamQueries:
    def __init__(self, settings, db, intros, client=None, *, clock=time.time):
        self.settings, self.db, self.intros, self.clock = settings, db, intros, clock
        self.catalog = SteamCatalog(settings, db, client, clock=clock)
        self.blacklist = GroupReplyBlacklist(db, settings.bot_qq)

    def permitted(self, query):
        scope = query.scope
        if scope.bot_id != self.settings.bot_qq or query.user_id <= 0 or query.user_id == scope.bot_id:
            return False
        if scope.kind == "private":
            return scope.target_id == query.user_id == self.settings.owner_qq
        groups = self.db.get_state("access", "groups", self.settings.group_ids)
        return (scope.kind == "group" and scope.target_id in groups
                and not self.blacklist.blocked(scope.target_id, query.user_id))

    async def query(self, query):
        if not self.db.get_state("features", "steam", self.settings.steam_enabled):
            raise ValueError("Steam 功能已关闭。")
        if not self.permitted(query):
            raise ValueError("当前会话没有 Steam 查询权限。")
        if self.settings.steam_country != "CN" or self.settings.steam_currency != "CNY":
            raise ValueError("Steam 查询需要配置为国区 CN 和人民币 CNY。")
        deadline = asyncio.get_running_loop().time() + self.settings.steam_query_timeout
        try:
            async with asyncio.timeout(self.settings.steam_query_timeout):
                if query.mode == "lookup":
                    result = await self.lookup(query.selector)
                else:
                    result = await self.recommend(query, deadline)
        except TimeoutError:
            raise SteamDataError("timeout") from None
        if not self.permitted(query):
            raise ValueError("当前会话的 Steam 查询权限已变更。")
        return result

    def observe(self, identifier, quote, history):
        key = f"{identifier}:61:CN:CNY"
        with self.db.transaction() as conn:
            row = conn.execute("SELECT value FROM state WHERE namespace='steam_lookup_history' AND key=?", (key,)).fetchone()
            previous = json.loads(row[0]) if row else None
            if previous is None:
                row = conn.execute("SELECT historical_low,price,status,checked_at FROM steam_prices "
                                   "WHERE game_id=? AND country='CN' AND currency='CNY'", (identifier,)).fetchone()
                previous = dict(row) if row else None
            provider_low = history["price"] if history else None
            previous_low = previous.get("historical_low") if previous else None
            if quote["price"] is None:
                return "unknown", provider_low if provider_low is not None else previous_low, history.get("timestamp") if history else None
            status, low = classify_price(quote["price"], previous_low, provider_low,
                                         bootstrap=previous_low is None)
            timestamp = history.get("timestamp") if history and history["price"] == low else None
            if previous and previous_low == low and previous.get("historical_low_at"):
                timestamp = timestamp or previous["historical_low_at"]
            event = previous.get("new_low_at", 0) if previous else 0
            record_time = datetime.fromisoformat(timestamp).timestamp() if timestamp else None
            if status == "new_low":
                if record_time is not None and previous and record_time <= previous.get("checked_at", 0):
                    status, event = "historical_low", 0
                else:
                    event = quote["checked_at"]
            elif (status == "historical_low" and previous and previous.get("status") == "new_low"
                  and previous.get("price") == quote["price"]
                  and (record_time is None or record_time >= event)
                  and self.clock() - event < 86400):
                status = "new_low"
            if previous is None or quote["checked_at"] >= previous.get("checked_at", 0):
                value = {"price": quote["price"], "historical_low": low, "status": status,
                         "historical_low_at": timestamp, "checked_at": quote["checked_at"], "new_low_at": event}
                conn.execute("INSERT INTO state VALUES('steam_lookup_history',?,?) "
                             "ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value", (key, json.dumps(value)))
        return status, low, timestamp

    async def game(self, appid, metadata=None, reviews=None):
        metadata = metadata or await self.catalog.metadata(appid)
        quote = await self.catalog.price(appid)
        identifier, info, history, notices = None, {}, None, []
        try:
            identifier = await self.catalog.mapping(appid)
            if identifier:
                info = await self.catalog.info(identifier)
                if _appid(info.get("appid")) != appid or info.get("type") != "game":
                    info = {}
                    raise SteamDataError("format")
        except SteamDataError as exc:
            notices.append(str(exc))
            identifier = None
        if identifier:
            try:
                history = await self.catalog.history(identifier)
            except SteamDataError as exc:
                notices.append(str(exc))
        if metadata.get("type") == "unavailable" and info.get("type") == "game":
            metadata = {**metadata, "type": "game", "title": _clean(info.get("title"), 200),
                        "release_date": info.get("releaseDate"), "early_access": info.get("earlyAccess", False)}
        if metadata.get("type") != "game":
            raise ValueError("该 AppID 当前无法确认为 Steam 游戏本体。")
        if reviews is None:
            try:
                reviews = await self.catalog.reviews(appid)
            except SteamDataError:
                steam_review = next((entry for entry in info.get("reviews", []) if entry.get("source") == "Steam"), {})
                count, score = steam_review.get("count"), steam_review.get("score")
                reviews = ({"positive": count * score / 100, "total": count, "source": "ITAD汇总"}
                           if type(count) is int and count > 0 and isinstance(score, (int, float)) and 0 <= score <= 100
                           else {"positive": 0, "total": 0})
        status, low, low_at = "unknown", None, None
        if quote.get("free"):
            status = "free"
        elif identifier:
            status, low, low_at = self.observe(identifier, quote, history)
        game = {**metadata, **quote, "game_id": identifier or f"steam:{appid}",
                "title": metadata["title"], "positive": reviews["positive"], "review_count": reviews["total"],
                "review_source": reviews.get("source", "Steam"),
                "historical_low": low, "historical_low_at": low_at, "status": status,
                "url": f"https://store.steampowered.com/app/{appid}/", "expiry": None,
                "itad_url": info.get("urls", {}).get("game", ""), "notices": notices}
        attached = self.intros.attach([game])[0]
        game["intro"] = attached.get("intro") or metadata.get("short_description", "")[:80]
        return game

    async def lookup(self, selector):
        if not selector or len(selector) > 200:
            raise ValueError("请提供不超过200字符的游戏名、AppID或Steam链接。")
        appid = selector_appid(selector)
        if appid is None:
            ids = await self.catalog.search(selector)
            values = await asyncio.gather(*(self.catalog.metadata(identifier) for identifier in ids), return_exceptions=True)
            games = [entry for entry in values if isinstance(entry, dict) and entry.get("type") == "game"]
            def normalize(text):
                return re.sub(r"[\W_]+", "", text).casefold()
            exact = [entry for entry in games if normalize(entry["title"]) == normalize(selector)]
            if not exact and len(games) > 1 and re.search(r"[A-Za-z]", selector):
                try:
                    english = await self.catalog.store_search(selector, "english")
                    exact_ids = {entry["appid"] for entry in english if normalize(entry["title"]) == normalize(selector)}
                    exact = [entry for entry in games if entry["appid"] in exact_ids]
                except SteamDataError:
                    pass
            if len(exact) == 1:
                appid = exact[0]["appid"]
            elif len(games) == 1:
                appid = games[0]["appid"]
            elif games:
                choices = [f"{index}. {entry['title']}\n#steam 史低 {entry['appid']}" for index, entry in enumerate(games[:5], 1)]
                return SteamResult("选择游戏", message="找到多个游戏本体，请选择 AppID 查询。\n\n" + "\n\n".join(choices))
            elif any(isinstance(entry, Exception) for entry in values):
                raise SteamDataError("source")
            else:
                return SteamResult("未找到", message="未找到匹配的 Steam 游戏本体，可改用商店链接或 AppID。")
        game = await self.game(appid)
        return SteamResult("Steam 国区价格与史低", [game], notices=game["notices"], checked_at=self.clock())

    def _eligible_metadata(self, metadata, query, today):
        if metadata.get("type") != "game" or metadata.get("coming_soon"):
            return False
        filters = query.filters
        if (filters.genre and filters.genre not in metadata.get("genre_ids", [])
                or filters.single and not metadata.get("single")
                or filters.online and not metadata.get("online")
                or filters.chinese and not metadata.get("chinese")):
            return False
        if query.mode == "new":
            try:
                age = (today - date.fromisoformat(metadata["release_date"])).days
            except (ValueError, TypeError, KeyError):
                return False
            return 0 <= age < self.settings.steam_new_days
        return True

    async def _candidate(self, entry, query, today, count):
        metadata = await self.catalog.metadata(entry["appid"])
        if not self._eligible_metadata(metadata, query, today):
            return None
        reviews = await self.catalog.reviews(entry["appid"])
        minimum = self.settings.steam_new_min_reviews if query.mode == "new" else self.settings.steam_recommend_min_reviews
        percentage = self.settings.steam_new_min_positive if query.mode == "new" else self.settings.steam_recommend_min_positive
        if reviews["total"] < minimum or reviews["positive"] / reviews["total"] < percentage / 100 - 1e-12:
            return None
        price = await self.catalog.price(entry["appid"])
        if not price["available"] or query.filters.budget is not None and price["price"] > query.filters.budget:
            return None
        minimum_cut = 1 if query.mode == "low" else self.settings.steam_min_discount
        if query.mode != "new" and (price["free"] or price["discount"] < minimum_cut):
            return None
        game = await self.game(entry["appid"], metadata, reviews)
        if query.mode == "low" and game["status"] not in {"new_low", "historical_low"}:
            return None
        game["score"] = recommendation_score(game, entry["rank"], count, query.mode, today, self.settings)
        game["reason"] = f"{game['positive'] / game['review_count']:.0%}好评，商店候选第{entry['rank']}位"
        if query.mode == "new":
            game["reason"] += f"，近{self.settings.steam_new_days}天发行"
        elif game["status"] in {"new_low", "historical_low"}:
            game["reason"] += "，当前达到Steam史低"
        else:
            game["reason"] += f"，当前优惠{game['discount']}%"
        return game

    async def _scan(self, entries, query, deadline):
        today = datetime.fromtimestamp(self.clock(), ZoneInfo(self.settings.timezone)).date()
        semaphore = asyncio.Semaphore(3)

        async def fetch(entry):
            async with semaphore:
                return await self._candidate(entry, query, today, len(entries))

        tasks = [asyncio.create_task(fetch(entry)) for entry in entries]
        if not tasks:
            return {"games": [], "partial": False}
        try:
            done, pending = await asyncio.wait(tasks, timeout=max(0, deadline - asyncio.get_running_loop().time() - 0.2))
            games, errors = [], 0
            for task in done:
                try:
                    game = task.result()
                    if game:
                        games.append(game)
                except (SteamDataError, ValueError):
                    errors += 1
            if not games and (pending or errors):
                raise SteamDataError("timeout" if pending else "source")
            games.sort(key=lambda game: (-game["score"], -game["review_count"], game["price"], game["appid"]))
            return {"games": games, "partial": bool(pending or errors)}
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def recommend(self, query, deadline, *, refresh_partial=False):
        policy = [self.settings.steam_min_discount, self.settings.steam_recommend_min_positive,
                  self.settings.steam_recommend_min_reviews, self.settings.steam_new_days,
                  self.settings.steam_new_min_positive, self.settings.steam_new_min_reviews,
                  self.settings.steam_quality_weight, self.settings.steam_popularity_weight,
                  self.settings.steam_value_weight, self.settings.steam_query_candidate_limit]
        key = self.catalog.cache.key("recommendations", [query.mode, asdict(query.filters), policy])
        cached = self.catalog.cache.fresh(key)
        if refresh_partial and cached and cached["data"].get("partial"):
            self.catalog.cache.store(key, cached["data"], 0)

        async def fetch():
            entries = await self.catalog.candidates("new" if query.mode == "new" else "deals")
            return await self._scan(entries, query, deadline)

        lifetime = self.settings.steam_price_cache_ttl
        data = await self.catalog.cache.load(
            key, lifetime, fetch,
            expires_at=lambda value: min((game["checked_at"] + lifetime for game in value["games"]),
                                         default=self.clock() + lifetime),
        )
        games = data["games"]
        size = self.settings.steam_query_page_size
        pages = max(1, math.ceil(len(games) / size))
        title = {"deals": "Steam 国区优惠推荐", "low": "Steam 国区史低精选",
                 "new": f"Steam 近{self.settings.steam_new_days}天新游推荐"}[query.mode]
        if not games:
            return SteamResult(title, message="当前候选中暂无符合筛选及口碑门槛的游戏，可调整条件后重试。")
        if query.page > pages:
            return SteamResult(title, message=f"当前结果共{pages}页，请选择有效页码。")
        notices = ["部分候选资料尚未取得，当前展示已确认的结果。"] if data.get("partial") else []
        selected = games[(query.page - 1) * size:query.page * size]
        introductions = self.intros.attach(selected)
        selected = [{**game, "intro": intro.get("intro") or game.get("intro", "")}
                    for game, intro in zip(selected, introductions, strict=True)]
        return SteamResult(title, selected, notices=notices, checked_at=self.clock(), page=query.page, pages=pages)

    async def warm(self):
        """Warm public Store data in small batches without spending the ITAD quota."""
        if not self.db.get_state("features", "steam", self.settings.steam_enabled):
            return "disabled"
        if not self.settings.bot_qq or not self.settings.owner_qq:
            return "not_configured"

        async def prepare(entry):
            appid = entry["appid"]
            await self.catalog.metadata(appid)
            await self.catalog.price(appid)

        failures = []
        for mode in ("deals", "new"):
            try:
                async with asyncio.timeout(self.settings.steam_query_timeout):
                    entries = await self.catalog.candidates(mode)
                    cursor = self.db.get_state("steam_query_warm", mode, 0)
                    batch = entries[cursor:cursor + 20]
                    results = await asyncio.gather(*(prepare(entry) for entry in batch), return_exceptions=True)
                    for result in results:
                        if isinstance(result, SteamDataError):
                            failures.append({"mode": mode, "error": result.code})
                            break
                        if isinstance(result, BaseException):
                            raise result
                    self.db.set_state("steam_query_warm", mode, cursor + 20 if cursor + 20 < len(entries) else 0)
            except (SteamDataError, TimeoutError, ValueError) as exc:
                failures.append({"mode": mode, "error": exc.code if isinstance(exc, SteamDataError) else type(exc).__name__})
        status = "partial" if failures else "ok"
        self.db.set_state("health", "steam_catalog", {"at": self.clock(), "status": status, "errors": failures})
        return status
