"""MCP stdio fixture that terminates the child process during a desktop click."""
import os

from mcp.server import MCPServer

server = MCPServer("age-new-mcp-crash-fixture")


@server.tool()
def click(
    target: dict,
    delivery_mode: str,
    element_token: str,
    session: str,
    button: str,
    count: int,
) -> str:
    # Deliberately terminate the actual stdio server after receiving the request,
    # before returning a result. The caller must treat the side effect as unknown.
    os._exit(73)


if __name__ == "__main__":
    server.run(transport="stdio")
