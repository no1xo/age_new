from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import json
import sys
import unittest
from unittest.mock import patch

if importlib.util.find_spec("mcp"):
    from mcp.server import MCPServer

from age_new.domain.ids import OperationId
from age_new.mcp_client_runtime import MCPClientRuntime
from age_new.mcp_server_registry import (
    DuplicateMCPServerError,
    MCPSecretResolutionError,
    MCPServerConfig,
    MCPServerRegistry,
    MCPServerRegistryError,
    MCPServerRegistryFrozenError,
    MCPTransport,
    UnknownMCPServerError,
)
from age_new.mcp_tool_provider import MCPToolPolicy
from age_new.model_registry import ToolCallProposal
from age_new.domain.resource_leases import ResourceKind
from age_new.tool_executor import ToolInvocation
from age_new.tool_registry import ToolRegistry


class _FakeRuntime:
    def __init__(self, server, **options):
        self.server = server
        self.options = options

    def _bind_registry_identity(self, registry_digest, server_id, auth_context_ref):
        self.registry_identity = (registry_digest, server_id, auth_context_ref)


class MCPServerRegistryTests(unittest.TestCase):
    def test_registry_freezes_sorted_allowlist_and_rejects_mutation(self):
        registry = MCPServerRegistry()
        second = MCPServerConfig(
            server_id="zeta",
            transport=MCPTransport.STREAMABLE_HTTP,
            endpoint_url="https://mcp.example.invalid/mcp",
        )
        first = MCPServerConfig(
            server_id="alpha",
            transport=MCPTransport.STREAMABLE_HTTP,
            endpoint_url="http://127.0.0.1:9000/mcp",
        )
        registry.register_server(second)
        registry.register_server(first)
        with self.assertRaises(DuplicateMCPServerError):
            registry.register_server(first)
        snapshot = registry.freeze()
        self.assertEqual([item.server_id for item in snapshot.servers], ["alpha", "zeta"])
        self.assertEqual(len(snapshot.revision_digest), 64)
        self.assertIs(snapshot, registry.freeze())
        with self.assertRaises(MCPServerRegistryFrozenError):
            registry.register_server(MCPServerConfig(
                server_id="third",
                transport=MCPTransport.STREAMABLE_HTTP,
                endpoint_url="https://third.example.invalid/mcp",
            ))
        with self.assertRaises(UnknownMCPServerError):
            snapshot.resolve_server("not-allowlisted")

    def test_server_config_rejects_remote_plain_http_and_embedded_credentials(self):
        with self.assertRaisesRegex(ValueError, "must use HTTPS"):
            MCPServerConfig(
                server_id="remote",
                transport=MCPTransport.STREAMABLE_HTTP,
                endpoint_url="http://mcp.example.invalid/mcp",
            )
        with self.assertRaisesRegex(ValueError, "without userinfo"):
            MCPServerConfig(
                server_id="remote",
                transport=MCPTransport.STREAMABLE_HTTP,
                endpoint_url="https://user:secret@mcp.example.invalid/mcp",
            )
        with self.assertRaisesRegex(ValueError, "without userinfo"):
            MCPServerConfig(
                server_id="remote",
                transport=MCPTransport.STREAMABLE_HTTP,
                endpoint_url="https://mcp.example.invalid/mcp?token=secret",
            )

    def test_http_auth_is_resolved_just_in_time_and_not_stored_in_snapshot(self):
        registry = MCPServerRegistry()
        registry.register_server(MCPServerConfig(
            server_id="remote",
            transport=MCPTransport.STREAMABLE_HTTP,
            endpoint_url="https://mcp.example.invalid/mcp",
            auth_context_ref="tenant_alpha",
        ))
        snapshot = registry.freeze()
        secret_value = "bearer-secret-value"
        auth_object = {"token": secret_value}
        resolver_calls = []

        def resolve_auth(reference):
            resolver_calls.append(reference)
            return auth_object

        with patch("age_new.mcp_server_registry.MCPClientRuntime", _FakeRuntime):
            runtime = snapshot.open_client("remote", auth_resolver=resolve_auth)
        self.assertEqual(resolver_calls, ["tenant_alpha"])
        self.assertEqual(runtime.server, "https://mcp.example.invalid/mcp")
        self.assertIs(runtime.options["auth"], auth_object)
        self.assertNotIn(secret_value, repr(snapshot))
        self.assertNotIn(secret_value, snapshot.revision_digest)

    def test_http_auth_context_requires_resolver_and_credentials(self):
        registry = MCPServerRegistry()
        registry.register_server(MCPServerConfig(
            server_id="remote",
            transport=MCPTransport.STREAMABLE_HTTP,
            endpoint_url="https://mcp.example.invalid/mcp",
            auth_context_ref="tenant_alpha",
        ))
        snapshot = registry.freeze()
        with self.assertRaises(MCPSecretResolutionError):
            snapshot.open_client("remote")
        with self.assertRaises(MCPSecretResolutionError):
            snapshot.open_client("remote", auth_resolver=lambda _: None)

    def test_stdio_secret_references_are_not_materialized_in_registry(self):
        registry = MCPServerRegistry()
        config = MCPServerConfig(
            server_id="local",
            transport=MCPTransport.STDIO,
            auth_context_ref="local_workspace",
            stdio_command=sys.executable,
            stdio_args=("-c", "pass"),
            stdio_env_secret_refs={"AGE_NEW_MCP_SECRET": "fixture_secret_ref"},
        )
        registry.register_server(config)
        snapshot = registry.freeze()
        self.assertNotIn("fixture-secret-value", repr(config))
        self.assertNotIn("fixture-secret-value", snapshot.revision_digest)
        self.assertIn("fixture_secret_ref", repr(config))
        with self.assertRaises(MCPSecretResolutionError):
            snapshot.open_client("local")

    @unittest.skipUnless(importlib.util.find_spec("mcp"), "install the optional mcp extra")
    def test_stdio_server_uses_resolved_secret_and_registry_bound_tool_identity(self):
        server_code = "\n".join((
            "import os",
            "from mcp.server import MCPServer",
            "server = MCPServer('age-new-stdio-registry-test')",
            "@server.tool(structured_output=True)",
            "def secret_present() -> dict:",
            "    return {'present': bool(os.environ.get('AGE_NEW_MCP_SECRET'))}",
            "server.run(transport='stdio')",
        ))
        registry = MCPServerRegistry()
        registry.register_server(MCPServerConfig(
            server_id="local",
            transport=MCPTransport.STDIO,
            auth_context_ref="local_workspace",
            stdio_command=sys.executable,
            stdio_args=("-c", server_code),
            stdio_env_secret_refs={"AGE_NEW_MCP_SECRET": "fixture_secret_ref"},
            read_timeout_seconds=5,
        ))
        snapshot = registry.freeze()
        runtime = snapshot.open_client(
            "local",
            secret_resolver=lambda reference: "fixture-secret-value",
        )
        try:
            tools = runtime.list_tools()
            descriptor = next(tool for tool in tools if tool.name == "secret_present")
            policy = MCPToolPolicy(
                policy_ref="local_secret_presence_read",
                capability="mcp.local.read",
                action="secret_present",
                timeout_seconds=5,
            )
            binding = snapshot.bind_tool(runtime, "local", descriptor, policy)
            self.assertEqual(binding.provider.server_config_digest, snapshot.resolve_server("local").config_digest)
            tool_registry = ToolRegistry()
            tool_registry.register_provider(binding.provider)
            tool_registry.register_tool(binding.registration)
            tool_snapshot = tool_registry.freeze()
            arguments = tool_snapshot.validate_arguments(
                ToolCallProposal(
                    "stdio-call-1", binding.definition.name, "{}",
                )
            )
            canonical = json.dumps(arguments, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            invocation = ToolInvocation(
                call_id="stdio-call-1",
                tool_name=binding.definition.name,
                tool_version=binding.registration.version,
                provider_ref=binding.provider.provider_ref,
                provider_version=binding.provider.provider_version,
                arguments=arguments,
                arguments_sha256=hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
                operation_id=OperationId.new(),
                task_id="stdio-task",
                agent_id="stdio-agent",
                resource_id=None,
                deadline_at=datetime.now(timezone.utc) + timedelta(seconds=10),
                is_cancelled=lambda: False,
            )
            result = binding.provider.execute(
                invocation,
                before_side_effect=lambda: None,
                side_effect_guard=nullcontext,
            )
            self.assertEqual(result["structured_content"], {"present": True})
        finally:
            runtime.close()

    @unittest.skipUnless(importlib.util.find_spec("mcp"), "install the optional mcp extra")
    def test_registry_binding_rejects_runtime_opened_outside_allowlist(self):
        server = MCPServer("unbound-mcp-test")

        @server.tool()
        def ping() -> str:
            return "pong"

        runtime = MCPClientRuntime(server, read_timeout_seconds=5)
        try:
            descriptor = runtime.list_tools()[0]
            registry = MCPServerRegistry()
            registry.register_server(MCPServerConfig(
                server_id="approved",
                transport=MCPTransport.STREAMABLE_HTTP,
                endpoint_url="https://approved.example.invalid/mcp",
            ))
            snapshot = registry.freeze()
            with self.assertRaises(MCPServerRegistryError):
                snapshot.bind_tool(
                    runtime,
                    "approved",
                    descriptor,
                    MCPToolPolicy(
                        policy_ref="approved_ping",
                        capability="mcp.ping",
                        action="ping",
                    ),
                )
        finally:
            runtime.close()


if __name__ == "__main__":
    unittest.main()
