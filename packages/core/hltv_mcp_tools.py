"""Bounded HLTV tool implementations shared by the MCP server and its tests."""

import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

from packages.core.chat import ConversationScope
from packages.core.cs_hltv import HltvClient, HltvError
from packages.core.cs_results import CsResults
from packages.core.db import Database
from packages.core.hltv_live import LiveHltv, LiveUnavailable
from packages.core.hltv_news import HltvNews
from packages.core.hltv_skill import query_hltv

MAX_TEXT = 3000
DEFAULT_RANKING = 10
MAX_RANKING = 30
MATCH_URL = "https://www.hltv.org/matches/{}"


def _clip(text: str, limit: int = MAX_TEXT) -> str:
    value = str(text or "").strip()
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _when(stamp, zone):
    return datetime.fromtimestamp(stamp, zone).strftime("%m-%d %H:%M") if stamp else "时间待定"


class HltvToolbox:
    """Everything the model may look up, without exposing the bot's permissions."""

    def __init__(self, settings=None, *, service=None, live=None, news=None, client=None,
                 clock=datetime.now):
        self.settings = settings
        self.clock = clock
        self.service = service
        self.live = live
        self.news_feed = news
        self.client = client

    # --- lazily built production dependencies -------------------------------
    def _settings(self):
        if self.settings is None:
            from packages.core.config import Settings

            self.settings = Settings()
        return self.settings

    def _service(self):
        if self.service is None:
            settings = self._settings()
            self.service = CsResults(settings, Database(settings.database_path))
        return self.service

    def _live(self):
        if self.live is None:
            self.live = LiveHltv(self._settings(), client=self.client)
        return self.live

    def _news(self):
        if self.news_feed is None:
            self.news_feed = HltvNews(timezone=self._settings().timezone)
        return self.news_feed

    def _client(self):
        if self.client is None:
            self.client = HltvClient(self._settings())
        return self.client

    def _zone(self):
        return ZoneInfo(self._settings().timezone)

    def _scope(self, group_id):
        settings = self._settings()
        return ConversationScope(settings.bot_qq, "group", int(group_id))

    # --- tools ---------------------------------------------------------------
    async def ranking(self, limit: int = DEFAULT_RANKING) -> str:
        try:
            size = max(1, min(MAX_RANKING, int(limit)))
        except (TypeError, ValueError):
            size = DEFAULT_RANKING
        try:
            rows = await self._live().ranking(size)
        except LiveUnavailable:
            return "HLTV 世界排名暂时无法获取。"
        if not rows:
            return "HLTV 世界排名暂时没有可显示的数据。"
        lines = [f"HLTV 世界排名（前 {len(rows)}）"]
        for row in rows:
            lines.append(f"#{row.position} {row.name}" + (f"  {row.points}" if row.points is not None else ""))
        return _clip("\n".join(lines))

    async def player(self, name: str) -> str:
        query = " ".join(str(name or "").split())[:60]
        if not query:
            return "请给出选手名。"
        try:
            hits = await self._live().players(query)
        except LiveUnavailable:
            return "HLTV 选手搜索暂时不可用。"
        if not hits:
            return f"HLTV 没有找到选手「{query}」。"
        rows = [f"HLTV 选手搜索：{query}"]
        rows.extend(f"{hit.name}\n{hit.url}" for hit in hits)
        return _clip("\n\n".join(rows))

    async def news(self) -> str:
        try:
            return _clip(await self._news().reply())
        except Exception:
            return "HLTV 新闻暂时无法获取。"

    async def schedule(self, group_id: int) -> str:
        try:
            entries = await self._service().schedule(int(group_id))
        except (ValueError, TypeError):
            return "这个群不在允许名单中。"
        except HltvError:
            return "HLTV 赛程暂时无法获取。"
        if not entries:
            return "本群今天没有关注的比赛。"
        zone = self._zone()
        lines = ["本群今日赛程"]
        for item in entries[:20]:
            teams = " vs ".join(item.teams) if item.teams else f"比赛 {item.match_id}"
            note = "（进行中）" if item.state == "live" else ""
            lines.append(f"{_when(item.start_at, zone)}  {teams}{note}")
            detail = " · ".join(piece for piece in (item.event_name, (item.stage or "")[:80]) if piece)
            if detail:
                lines.append(f"    赛事：{detail}")
        return _clip("\n".join(lines))

    async def results(self, group_id: int, team: str = "") -> str:
        return await self._stored(group_id, "赛果", team)

    async def veto(self, group_id: int, team: str = "") -> str:
        return await self._stored(group_id, "BP", team)

    async def _stored(self, group_id, mode, target):
        try:
            scope = self._scope(group_id)
        except (TypeError, ValueError):
            return "请给出群号。"
        try:
            text = await asyncio.to_thread(query_hltv, self._service(), scope, mode, str(target or ""))
        except Exception:
            return "本群没有可读取的这类资料。"
        return _clip(text)

    async def match(self, match_id: int) -> str:
        try:
            number = int(match_id)
        except (TypeError, ValueError):
            number = 0
        if not 0 < number < 10**10:
            return "请给出 HLTV 比赛 ID。"
        try:
            match = await self._client().match(MATCH_URL.format(number))
        except HltvError:
            return "这场比赛暂时无法从 HLTV 读取。"
        zone = self._zone()
        lines = [f"{match.teams[0]} vs {match.teams[1]} · {match.state}"]
        if match.series_score:
            lines.append(f"比分 {match.series_score[0]}-{match.series_score[1]}")
        context = " · ".join(piece for piece in (match.event, match.stage[:80]) if piece)
        if context:
            lines.append(context)
        if match.start_at:
            lines.append(f"开赛 {_when(match.start_at, zone)}")
        for game in match.maps:
            score = f"{game.score[0]}-{game.score[1]}" if game.score else "-"
            lines.append(f"图{game.number} {game.name} {score}" + ("" if game.finished else "（未结束）"))
        if match.veto:
            lines.append("BP：")
            lines.extend(match.veto[:12])
        return _clip("\n".join(lines))


TOOLS = ("hltv_ranking", "hltv_player", "hltv_news", "hltv_schedule",
         "hltv_results", "hltv_veto", "hltv_match")
GROUP_TOOLS = {"hltv_schedule", "hltv_results", "hltv_veto"}
