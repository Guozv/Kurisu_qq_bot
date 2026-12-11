"""Optional HTTP transport for the seven HLTV lookup tools."""
from packages.core.hltv_mcp_tools import HltvToolbox
from packages.core.hltv_tool_registry import create_registry

mcp = create_registry(HltvToolbox())


def main():
    mcp.run(transport="streamable-http")


if __name__ == "__main__":
    main()
