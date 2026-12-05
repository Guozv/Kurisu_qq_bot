"""Small MCP client that turns the HLTV tool server into LLM tool calls."""

import asyncio
import time

try:  # The dependency may be absent from an older image; the bot still runs.
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client
except ImportError:  # pragma: no cover - exercised only without the extra
    ClientSession = None
    streamablehttp_client = None

from packages.core.hltv_mcp_tools import GROUP_TOOLS

TOOLS_TTL = 300
CONNECT_TIMEOUT = 20
CALL_TIMEOUT = 30
MAX_RESULT = 4000
MAX_DESCRIPTION = 400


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
        if name in GROUP_TOOLS:
            payload["group_id"] = int(group_id)

        async def run(session):
            return await session.call_tool(name, payload)

        result = await asyncio.wait_for(self._with_session(run), CALL_TIMEOUT)
        texts = [block.text for block in result.content
                 if getattr(block, "type", "") == "text" and getattr(block, "text", "")]
        text = "\n".join(texts).strip()
        if not text:
            text = "工具执行失败。" if getattr(result, "isError", False) else "工具没有返回内容。"
        return text[:MAX_RESULT]
