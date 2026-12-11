"""Small MCP client that turns the HLTV tool server into LLM tool calls."""

import asyncio
import re
import time
from datetime import date
from types import SimpleNamespace

from packages.core.competition import competition_supports

try:  # The dependency may be absent from an older image; the bot still runs.
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client
except ImportError:  # pragma: no cover - exercised only without the extra
    ClientSession = None
    streamablehttp_client = None


TOOLS_TTL = 300
CONNECT_TIMEOUT = 20
CALL_TIMEOUT = 30
MAX_RESULT = 4000
MAX_DESCRIPTION = 400


def has_tool_records(name, result):
    """Classify existing server text envelopes without interpreting arbitrary footer words."""
    if not isinstance(result, str) or not result.strip():
        return False
    lines = result.strip().splitlines()
    header = lines[0].strip()
    if name in {"hltv_results", "hltv_veto", "hltv_schedule"}:
        if not (header.startswith(("HLTV · ", "本群今日赛程")) and len(lines) > 1):
            return False
        return any(re.search(r"比赛 ID\s+\d+|https://www\.hltv\.org/matches/\d+|"
                             r"\bvs\b|\d+\s*[-–:]\s*\d+", line, re.I)
                   for line in lines[1:] if not line.startswith("HLTV · "))
    if name == "hltv_ranking":
        return bool(re.search(r"#\d+\s+\S+", result)) and header.startswith("HLTV 世界排名")
    if name == "hltv_match":
        return bool(re.search(r"\bvs\b", header, re.I)) and len(lines) > 1
    if name == "hltv_player":
        return header.startswith("HLTV 选手搜索") and "/player/" in result
    if name == "hltv_news":
        return len(lines) > 1 and bool(re.search(r"https?://|20\d\d|\d\d-\d\d", result))
    return not re.search(r"^(?:工具(?:没有|参数|暂时|执行失败)|暂无|未找到|没有找到)", header)


def tool_supports_outlook(body, question, team, event, observed_match_time=None):
    """Legacy formatted result text must also contain dated, event-specific facts."""
    today = date.today()
    for block in body.split("\n\n"):
        when = observed_match_time
        day = re.search(r"(?<!\d)(?:(20\d\d)-)?(\d\d)-(\d\d)(?!\d)", block)
        if day:
            when = f"{day[1] or today.year}-{day[2]}-{day[3]}"
        if not when:
            continue
        row = SimpleNamespace(title=event, text=" ".join(block.split()), summary="",
                              event_date=when, date=None)
        if competition_supports(question, team, row, event, today):
            return True
    return False


def openai_tool(tool) -> dict:
    """Convert one MCP tool into an OpenAI function tool without the group handle."""
    schema = dict(getattr(tool, "inputSchema", None) or {"type": "object", "properties": {}})
    properties = dict(schema.get("properties") or {})
    properties.pop("group_id", None)
    required = [item for item in schema.get("required") or [] if item != "group_id"]
    schema.update(properties=properties, required=required)
    return {"type": "function", "function": {
        "name": tool.name,
        "description": (getattr(tool, "description", "") or "")[:MAX_DESCRIPTION],
        "parameters": schema,
    }}


class HltvMcpClient:
    def __init__(self, settings=None, *, url=None, clock=time.monotonic):
        configured = url if url is not None else getattr(settings, "hltv_mcp_url", "")
        self.url = (configured or "").strip()
        self._clock = clock
        self._tools = None
        self._tools_at = 0.0

    @property
    def enabled(self) -> bool:
        return bool(self.url) and ClientSession is not None

    async def _with_session(self, action):
        async with streamablehttp_client(self.url) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                return await action(session)

    async def tools(self) -> tuple[dict, ...]:
        if not self.enabled:
            return ()
        now = self._clock()
        if self._tools is not None and now - self._tools_at < TOOLS_TTL:
            return self._tools
        listing = await asyncio.wait_for(self._with_session(lambda session: session.list_tools()),
                                         CONNECT_TIMEOUT)
        tools = tuple(openai_tool(tool) for tool in listing.tools)
        self._tools, self._tools_at = tools, now
        return tools

    async def call(self, name: str, arguments: dict, *, group_id: int) -> str:
        if not self.enabled:
            raise ValueError("HLTV MCP is not configured")
        tools = await self.tools()
        if name not in {tool["function"]["name"] for tool in tools}:
            raise ValueError("Unknown HLTV tool")
        payload = dict(arguments or {})
        # The server toolbox imports chat types. Load group metadata only at dispatch.
        from packages.core.hltv_mcp_tools import GROUP_TOOLS
        if name in GROUP_TOOLS:
            payload["group_id"] = int(group_id)

        async def run(session):
            return await session.call_tool(name, payload)

        result = await asyncio.wait_for(self._with_session(run), CALL_TIMEOUT)
        texts = [block.text for block in result.content
                 if getattr(block, "type", "") == "text" and getattr(block, "text", "")]
        text = "\n".join(texts).strip()
        if getattr(result, 'isError', False):
            return '工具执行失败。'
        if not text:
            text = '工具没有返回内容。'
        return text[:MAX_RESULT]
