"""MCP client package (stdlib-only)."""

from .client import (  # noqa: F401
    MCPError,
    MCPManager,
    MCPServerSpec,
    MCPTool,
    HttpMCPClient,
    StdioMCPClient,
    load_server_specs,
    safe_tool_name,
)

__all__ = ["MCPError", "MCPManager", "MCPServerSpec", "MCPTool", "HttpMCPClient",
           "StdioMCPClient", "load_server_specs", "safe_tool_name"]
