import hashlib
import importlib.util
import json
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import MappingProxyType
import unittest

if importlib.util.find_spec("mcp"):
    from mcp.server import MCPServer

from age_new.domain.ids import OperationId, ResourceId
from age_new.domain.resource_leases import ResourceKind
from age_new.mcp_client_runtime import MCPClientRuntime
from age_new.mcp_tool_provider import (
    MCPToolPolicy,
    MCPToolPolicyError,
    MCPToolSchemaChanged,
    _normalize_closed_schema,
    build_mcp_tool_binding,
)
from age_new.model_registry import ToolCallProposal
from age_new.tool_executor import ToolInvocation
from age_new.tool_registry import ToolRegistry


@unittest.skipUnless(importlib.util.find_spec("mcp"), "install the optional mcp extra")
class MCPToolProviderTests(unittest.TestCase):
    def setUp(self):
        from mcp.types import ToolAnnotations

        self.server = MCPServer("age-new-mcp-provider-test")
        self.effects = []

        @self.server.tool(
            structured_output=True,
            annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True),
        )
        def lookup(query: str, limit: int = 5) -> dict:
            return {"query": query, "limit": limit}

        @self.server.tool(structured_output=True)
        def write_file(path: str, content: str) -> dict:
            self.effects.append((path, content))
            return {"path": path, "written": True}

        self.runtime = MCPClientRuntime(self.server, read_timeout_seconds=5)
        self.addCleanup(self.runtime.close)
        self.tools = {item.name: item for item in self.runtime.list_tools()}

    def _policy(self, *, side_effect=False):
        if side_effect:
            return MCPToolPolicy(
                policy_ref="workspace_file_write",
                capability="workspace.write",
                action="write_file",
                side_effect=True,
                requires_approval=True,
                resource_scope_required=True,
                resource_kind=ResourceKind.FILE,
                resource_identity_pointers=("/path",),
                idempotency_required=True,
                timeout_seconds=5,
            )
        return MCPToolPolicy(
            policy_ref="mcp_lookup_read",
            capability="mcp.lookup",
            action="lookup",
            timeout_seconds=5,
        )

    def _invocation(self, binding, arguments, resource_id=None):
        canonical = json.dumps(
            arguments, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        )
        return ToolInvocation(
            call_id="mcp-call-1",
            tool_name=binding.definition.name,
            tool_version=binding.registration.version,
            provider_ref=binding.provider.provider_ref,
            provider_version=binding.provider.provider_version,
            arguments=MappingProxyType(arguments),
            arguments_sha256=hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
            operation_id=OperationId.new(),
            task_id="mcp-task-test",
            agent_id="mcp-agent-test",
            resource_id=str(resource_id) if resource_id is not None else None,
            deadline_at=datetime.now(timezone.utc) + timedelta(seconds=10),
            is_cancelled=lambda: False,
        )

    def test_read_only_mcp_tool_is_registered_and_called_through_provider_contract(self):
        descriptor = self.tools["lookup"]
        self.assertFalse(descriptor.annotations["readOnlyHint"])
        self.assertTrue(descriptor.annotations["destructiveHint"])
        binding = build_mcp_tool_binding(
            self.runtime,
            descriptor,
            self._policy(),
            server_id="workspace",
            auth_context_ref="tenant_readonly",
        )
        self.assertFalse(binding.registration.side_effect)
        registry = ToolRegistry()
        registry.register_provider(binding.provider)
        registry.register_tool(binding.registration)
        snapshot = registry.freeze()
        arguments = snapshot.validate_arguments(ToolCallProposal(
            "lookup-call-1", binding.definition.name, '{"query":"needle"}',
        ))
        self.assertEqual(arguments, {"query": "needle"})
        self.assertEqual(
            snapshot.resolve_tool_provider(binding.definition.name),
            binding.provider,
        )

        guard_state = {"entered": False, "authorized": False}

        @contextmanager
        def guard():
            guard_state["entered"] = True
            try:
                yield
            finally:
                guard_state["entered"] = False

        def before_side_effect():
            self.assertTrue(guard_state["entered"])
            guard_state["authorized"] = True

        result = binding.provider.execute(
            self._invocation(binding, arguments),
            before_side_effect=before_side_effect,
            side_effect_guard=guard,
        )
        self.assertTrue(guard_state["authorized"])
        self.assertEqual(result["structured_content"], {"query": "needle", "limit": 5})
        self.assertEqual(self.effects, [])

    def test_side_effect_tool_uses_local_resource_scope_and_guard(self):
        descriptor = self.tools["write_file"]
        binding = build_mcp_tool_binding(
            self.runtime,
            descriptor,
            self._policy(side_effect=True),
            server_id="workspace",
            auth_context_ref="tenant_editor",
        )
        registry = ToolRegistry()
        registry.register_provider(binding.provider)
        registry.register_tool(binding.registration)
        snapshot = registry.freeze()
        arguments = snapshot.validate_arguments(ToolCallProposal(
            "write-call-1",
            binding.definition.name,
            '{"path":"reports/out.txt","content":"verified"}',
        ))
        resource_id = binding.provider.resource_id(arguments)
        self.assertIsInstance(resource_id, ResourceId)
        self.assertEqual(
            resource_id,
            binding.provider.resource_id({
                "path": "reports/out.txt",
                "content": "different-content",
            }),
        )
        self.assertNotEqual(
            resource_id,
            binding.provider.resource_id({
                "path": "reports/other.txt",
                "content": "verified",
            }),
        )

        guard_state = {"entered": False}

        @contextmanager
        def guard():
            guard_state["entered"] = True
            try:
                yield
            finally:
                guard_state["entered"] = False

        def before_side_effect():
            self.assertTrue(guard_state["entered"])

        result = binding.provider.execute(
            self._invocation(binding, arguments, resource_id),
            before_side_effect=before_side_effect,
            side_effect_guard=guard,
        )
        self.assertEqual(result["structured_content"], {
            "path": "reports/out.txt", "written": True,
        })
        self.assertEqual(self.effects, [("reports/out.txt", "verified")])
        self.assertFalse(guard_state["entered"])

    def test_binding_is_pinned_to_exact_discovery_schema(self):
        descriptor = self.tools["lookup"]
        changed = replace(
            descriptor,
            input_schema_json=json.dumps({
                "type": "object",
                "properties": {"different": {"type": "string"}},
                "additionalProperties": False,
            }, sort_keys=True, separators=(",", ":")),
        )
        with self.assertRaises(MCPToolSchemaChanged):
            build_mcp_tool_binding(
                self.runtime,
                changed,
                self._policy(),
                server_id="workspace",
                auth_context_ref="tenant_readonly",
            )

    def test_remote_annotations_do_not_supply_execution_policy(self):
        with self.assertRaises(MCPToolPolicyError):
            MCPToolPolicy(
                policy_ref="unsafe_write",
                capability="workspace.write",
                action="write_file",
                side_effect=True,
            )

    def test_schema_driven_http_header_parameters_fail_closed(self):
        with self.assertRaisesRegex(MCPToolPolicyError, "header-parameter"):
            _normalize_closed_schema({
                "type": "object",
                "properties": {
                    "token": {"type": "string", "x-mcp-header": "Authorization"},
                },
                "required": ["token"],
            })

    def test_binding_names_are_namespaced_and_provider_identity_is_auth_scoped(self):
        descriptor = self.tools["lookup"]
        first = build_mcp_tool_binding(
            self.runtime, descriptor, self._policy(),
            server_id="workspace", auth_context_ref="tenant_alpha",
        )
        second = build_mcp_tool_binding(
            self.runtime, descriptor, self._policy(),
            server_id="workspace", auth_context_ref="tenant_beta",
        )
        self.assertNotEqual(first.definition.name, second.definition.name)
        self.assertNotEqual(first.provider.provider_ref, second.provider.provider_ref)
        self.assertNotEqual(
            first.provider.provider_config_digest,
            second.provider.provider_config_digest,
        )


if __name__ == "__main__":
    unittest.main()
