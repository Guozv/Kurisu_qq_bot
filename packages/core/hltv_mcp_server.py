"""MCP server exposing HLTV lookups to the chat model.

Run as its own compose service next to qqbot:

    python -m packages.core.hltv_mcp_server
"""

import os

from mcp.server.fastmcp import FastMCP

from packages.core.hltv_mcp_tools import HltvToolbox

mcp = FastMCP(
    "hltv-data",
    instructions=(
        "Read-only HLTV data. Ranking, player search, news and a single match are live. "
        "Schedule, results and map veto only cover the group passed as group_id."
    ),
    host="0.0.0.0",
    port=int(os.environ.get("HLTV_MCP_PORT", "8765")),
    streamable_http_path="/mcp",
    stateless_http=True,
)
_toolbox = HltvToolbox()


@mcp.tool()
async def hltv_ranking(limit: int = 10) -> str:
    """Current HLTV world team ranking with points (1-30 rows)."""
    return await _toolbox.ranking(limit)


@mcp.tool()
async def hltv_player(name: str) -> str:
    """Search HLTV players by nickname or real name and return their profile links."""
    return await _toolbox.player(name)


@mcp.tool()
async def hltv_news() -> str:
    """Latest headlines from the official HLTV news RSS feed."""
    return await _toolbox.news()


@mcp.tool()
async def hltv_schedule(group_id: int) -> str:
    """Today's matches that this QQ group follows, with local start times."""
    return await _toolbox.schedule(group_id)


@mcp.tool()
async def hltv_results(group_id: int, team: str = "") -> str:
    """Map and series results already collected for this QQ group, optionally filtered by team."""
    return await _toolbox.results(group_id, team)


@mcp.tool()
async def hltv_veto(group_id: int, team: str = "") -> str:
    """Map veto (ban/pick) records already collected for this QQ group."""
    return await _toolbox.veto(group_id, team)


@mcp.tool()
async def hltv_match(match_id: int) -> str:
    """Read one HLTV match by numeric ID: teams, score, maps and veto."""
    return await _toolbox.match(match_id)


def main():
    mcp.run(transport="streamable-http")


if __name__ == "__main__":
    main()
