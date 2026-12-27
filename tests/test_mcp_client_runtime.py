import importlib.util
import sys
import unittest

if importlib.util.find_spec("mcp"):
    from mcp.server import MCPServer

from age_new.mcp_client_runtime import (
    MCPClientClosed,
    MCPClientRuntime,
    MCPRequestTimeout,
)


@unittest.skipUnless(importlib.util.find_spec("mcp"), "install the optional mcp extra")
class MCPClientRuntimeTests(unittest.TestCase):
    def test_in_process_server_discovery_and_tool_call_use_official_client(self):
        server = MCPServer("age-new-mcp-runtime-test")

        @server.tool(structured_output=True)
        def multiply(left: int, right: int) -> dict:
            return {"product": left * right}

        with MCPClientRuntime(server, read_timeout_seconds=5) as runtime:
            self.assertIsInstance(runtime.protocol_version, str)
            self.assertIsNotNone(runtime.server_capabilities)
            tools = runtime.list_tools()
            self.assertEqual([tool.name for tool in tools], ["multiply"])
            self.assertEqual(tools[0].input_schema["type"], "object")
            self.assertIsNone(tools[0].annotations)
            result = runtime.call_tool(
                "multiply", {"left": 6, "right": 7}, timeout_seconds=2,
            )
            self.assertFalse(result.is_error)
            self.assertEqual(result.structured_content, {"product": 42})
            with self.assertRaises(KeyError):
                runtime.call_tool("not_discovered", {}, timeout_seconds=1)

        with self.assertRaises(MCPClientClosed):
            runtime.list_tools()

    def test_remote_plain_http_and_url_credentials_are_rejected_before_connect(self):
        with self.assertRaisesRegex(ValueError, "must use HTTPS"):
            MCPClientRuntime("http://mcp.example.invalid/mcp")
        with self.assertRaisesRegex(ValueError, "without userinfo"):
            MCPClientRuntime("https://user:secret@mcp.example.invalid/mcp")
        with self.assertRaisesRegex(ValueError, "without userinfo"):
            MCPClientRuntime("https://mcp.example.invalid/mcp?token=secret")

    def test_loopback_http_is_permitted_but_stdio_command_must_be_absolute(self):
        with self.assertRaisesRegex(RuntimeError, "did not declare the tools capability"):
            MCPClientRuntime("http://127.0.0.1:1/mcp", read_timeout_seconds=0.2)
        from mcp.client.stdio import StdioServerParameters

        with self.assertRaisesRegex(ValueError, "absolute executable path"):
            MCPClientRuntime(StdioServerParameters(command="python", args=["-c", "pass"]))

    def test_timeout_is_bounded_and_does_not_retry_the_remote_call(self):
        import anyio

        server = MCPServer("age-new-mcp-timeout-test")
        calls = {"count": 0}

        @server.tool()
        async def slow() -> str:
            calls["count"] += 1
            await anyio.sleep(1)
            return "done"

        runtime = MCPClientRuntime(server, read_timeout_seconds=5)
        try:
            runtime.list_tools()
            with self.assertRaises((MCPRequestTimeout, TimeoutError)):
                runtime.call_tool("slow", {}, timeout_seconds=0.2)
            self.assertEqual(calls["count"], 1)
        finally:
            runtime.close()


if __name__ == "__main__":
    unittest.main()
