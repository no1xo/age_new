from hashlib import sha256
import importlib.util
import unittest

from age_new.domain.ids import ResourceId
from age_new.domain.resource_leases import ResourceKind
from age_new.model_registry import ToolCallProposal, ToolDefinition
from age_new.tool_registry import (
    DuplicateToolError,
    ToolArgumentValidationError,
    ToolRegistration,
    ToolRegistry,
    ToolRegistryError,
    ToolSchemaError,
    UnknownToolError,
)


class _Provider:
    provider_ref = "workspace-provider"
    provider_version = "2.1.0"
    provider_config_digest = "a" * 64
    resource_kind = ResourceKind.FILE

    def __init__(self):
        self.execute_calls = 0

    def resource_id(self, arguments):
        return ResourceId("workspace-file:" + sha256(str(arguments["path"]).encode()).hexdigest())

    def execute(self, invocation, *, before_side_effect, side_effect_guard):
        self.execute_calls += 1
        return {"ok": True}


def _schema():
    return {
        "type": "object",
        "properties": {
            "path": {"type": "string", "minLength": 1, "maxLength": 256},
            "overwrite": {"type": "boolean"},
        },
        "required": ["path", "overwrite"],
        "additionalProperties": False,
    }


def _registration(**overrides):
    values = {
        "definition": ToolDefinition.from_schema(
            "workspace_write_v1", _schema(), "Write a file in an authorized workspace",
        ),
        "version": "1.0.0",
        "provider_ref": "workspace-provider",
        "provider_version": "2.1.0",
        "provider_config_digest": "a" * 64,
        "capability": "workspace.write",
        "action": "write_file",
        "resource_kind": ResourceKind.FILE,
        "requires_approval": False,
        "result_retention_class": "standard",
        "side_effect": True,
        "resource_scope_required": True,
        "idempotency_required": True,
        "max_argument_bytes": 1024,
        "max_result_bytes": 2048,
        "timeout_seconds": 10.0,
    }
    values.update(overrides)
    return ToolRegistration(**values)


@unittest.skipUnless(importlib.util.find_spec("jsonschema"), "install the optional tools extra")
class ToolRegistryTests(unittest.TestCase):
    def setUp(self):
        self.registry = ToolRegistry()
        self.provider = _Provider()
        self.registry.register_provider(self.provider)

    def test_freeze_produces_stable_version_pinned_snapshot(self):
        registration = _registration()
        self.registry.register_tool(registration)
        snapshot = self.registry.freeze()
        self.assertEqual(snapshot, self.registry.freeze())
        self.assertEqual(snapshot.definitions, (registration.definition,))
        self.assertEqual(len(snapshot.revision_digest), 64)
        self.assertEqual(snapshot.resolve_tool("workspace_write_v1"), registration)
        self.assertIs(snapshot.resolve_provider("workspace-provider"), self.provider)
        self.assertIs(snapshot.resolve_tool_provider("workspace_write_v1"), self.provider)
        proposal = ToolCallProposal(
            "call-resource", "workspace_write_v1",
            '{"path":"reports/result.txt","overwrite":false}',
        )
        self.assertEqual(
            snapshot.resource_id_for(proposal),
            ResourceId("workspace-file:" + sha256(b"reports/result.txt").hexdigest()),
        )
        self.provider.provider_version = "2.2.0"
        with self.assertRaises(ToolRegistryError):
            snapshot.resolve_tool_provider("workspace_write_v1")
        self.provider.provider_version = "2.1.0"
        self.provider.provider_config_digest = "b" * 64
        with self.assertRaises(ToolRegistryError):
            snapshot.resolve_tool_provider("workspace_write_v1")
        with self.assertRaises(ToolRegistryError):
            self.registry.register_tool(_registration(
                definition=ToolDefinition.from_schema("another_tool", _schema()),
            ))
        with self.assertRaises(ToolRegistryError):
            self.registry.register_provider(_Provider())

    def test_registry_revision_digest_is_deterministic(self):
        first = ToolRegistry()
        first.register_provider(_Provider())
        first.register_tool(_registration())
        second = ToolRegistry()
        second.register_provider(_Provider())
        second.register_tool(_registration())
        self.assertEqual(first.freeze().revision_digest, second.freeze().revision_digest)

    def test_provider_must_be_registered_and_version_must_match(self):
        registry = ToolRegistry()
        with self.assertRaises(ToolRegistryError):
            registry.register_tool(_registration())
        with self.assertRaises(ToolRegistryError):
            self.registry.register_tool(_registration(provider_version="9.9.9"))
        with self.assertRaises(ToolRegistryError):
            self.registry.register_tool(_registration(provider_config_digest="b" * 64))

    def test_duplicate_provider_and_tool_names_are_rejected(self):
        with self.assertRaises(DuplicateToolError):
            self.registry.register_provider(_Provider())
        registration = _registration()
        self.registry.register_tool(registration)
        with self.assertRaises(DuplicateToolError):
            self.registry.register_tool(registration)

    def test_schema_valid_arguments_are_returned_without_executing_provider(self):
        self.registry.register_tool(_registration())
        snapshot = self.registry.freeze()
        proposal = ToolCallProposal(
            "call-1", "workspace_write_v1",
            '{"path":"reports/result.txt","overwrite":false}',
        )
        self.assertEqual(
            snapshot.validate_arguments(proposal),
            {"path": "reports/result.txt", "overwrite": False},
        )
        self.assertEqual(self.provider.execute_calls, 0)

    def test_argument_canonical_digest_is_stable_and_rejects_ambiguous_json(self):
        self.registry.register_tool(_registration())
        snapshot = self.registry.freeze()
        proposal = ToolCallProposal(
            "call-canonical", "workspace_write_v1",
            '{ "overwrite": false, "path": "reports/result.txt" }',
        )
        expected = ToolCallProposal(
            "call-canonical-2", "workspace_write_v1",
            '{"path":"reports/result.txt","overwrite":false}',
        )
        self.assertEqual(
            snapshot.canonical_arguments_json(proposal),
            snapshot.canonical_arguments_json(expected),
        )
        self.assertEqual(
            snapshot.arguments_sha256(proposal),
            snapshot.arguments_sha256(expected),
        )
        for arguments in (
            '{"path":"safe.txt","path":"other.txt","overwrite":false}',
            '{"path":"safe.txt","overwrite":NaN}',
            '{"path":"safe.txt","overwrite":false,"extra":Infinity}',
        ):
            with self.subTest(arguments=arguments):
                with self.assertRaises(ValueError):
                    ToolCallProposal(
                        "call-malformed", "workspace_write_v1", arguments,
                    )

    def test_missing_required_extra_property_and_wrong_type_fail_closed(self):
        self.registry.register_tool(_registration())
        snapshot = self.registry.freeze()
        invalid_arguments = (
            '{"path":"file.txt"}',
            '{"path":"file.txt","overwrite":false,"unexpected":true}',
            '{"path":42,"overwrite":false}',
        )
        for index, arguments in enumerate(invalid_arguments):
            proposal = ToolCallProposal(f"call-{index}", "workspace_write_v1", arguments)
            with self.assertRaises(ToolArgumentValidationError) as raised:
                snapshot.validate_arguments(proposal)
            self.assertNotIn("file.txt", str(raised.exception))

    def test_argument_byte_limit_and_unknown_tool_are_enforced(self):
        self.registry.register_tool(_registration(max_argument_bytes=16))
        snapshot = self.registry.freeze()
        proposal = ToolCallProposal(
            "call-large", "workspace_write_v1",
            '{"path":"a-very-long-path.txt","overwrite":false}',
        )
        with self.assertRaises(ToolArgumentValidationError):
            snapshot.validate_arguments(proposal)
        with self.assertRaises(UnknownToolError):
            snapshot.resolve_tool("unregistered_tool")

    def test_side_effecting_tools_require_scope_and_idempotency(self):
        with self.assertRaises(ValueError):
            _registration(resource_scope_required=False)
        with self.assertRaises(ValueError):
            _registration(idempotency_required=False)
        with self.assertRaises(ValueError):
            _registration(resource_kind=None)
        with self.assertRaises(ValueError):
            _registration(resource_scope_required=True, resource_kind=None)

    def test_schema_requires_strict_closed_objects_and_rejects_remote_refs(self):
        loose = {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        }
        with self.assertRaises(ToolSchemaError):
            self.registry.register_tool(_registration(
                definition=ToolDefinition.from_schema("loose_tool", loose),
            ))
        remote_ref = {
            "type": "object",
            "properties": {"path": {"$ref": "https://example.invalid/schema.json"}},
            "required": ["path"],
            "additionalProperties": False,
        }
        with self.assertRaises(ToolSchemaError):
            self.registry.register_tool(_registration(
                definition=ToolDefinition.from_schema("remote_ref_tool", remote_ref),
            ))

    def test_optional_declared_properties_are_supported_in_closed_objects(self):
        optional_schema = {
            "type": "object",
            "properties": {
                "query": {"type": "string", "minLength": 1},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
            },
            "required": ["query"],
            "additionalProperties": False,
        }
        registration = _registration(
            definition=ToolDefinition.from_schema("optional_lookup", optional_schema),
        )
        self.registry.register_tool(registration)
        snapshot = self.registry.freeze()
        self.assertEqual(
            snapshot.validate_arguments(ToolCallProposal(
                "optional-1", "optional_lookup", '{"query":"needle"}',
            )),
            {"query": "needle"},
        )
        self.assertEqual(
            snapshot.validate_arguments(ToolCallProposal(
                "optional-2", "optional_lookup", '{"query":"needle","limit":5}',
            )),
            {"query": "needle", "limit": 5},
        )
        with self.assertRaises(ToolArgumentValidationError):
            snapshot.validate_arguments(ToolCallProposal(
                "optional-3", "optional_lookup", '{"limit":5}',
            ))

    def test_regex_schema_constraints_are_rejected(self):
        pattern_schema = {
            "type": "object",
            "properties": {"path": {"type": "string", "pattern": ".*"}},
            "required": ["path"],
            "additionalProperties": False,
        }
        with self.assertRaises(ToolSchemaError):
            self.registry.register_tool(_registration(
                definition=ToolDefinition.from_schema("pattern_tool", pattern_schema),
            ))

    def test_tool_registration_resource_limits_are_bounded(self):
        with self.assertRaises(ValueError):
            _registration(max_argument_bytes=0)
        with self.assertRaises(ValueError):
            _registration(max_result_bytes=10_485_761)
        with self.assertRaises(ValueError):
            _registration(timeout_seconds=301)


if __name__ == "__main__":
    unittest.main()
