import json
"""Deterministic tests for the locally constrained Cua Driver MCP adapter."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import os
import plistlib
import sys
import tempfile
import unittest

from age_new.domain.ids import ExecutionSessionId
from age_new.domain.resource_leases import CHROMIUM_BROWSER_RESOURCE_ID, ResourceKind
from age_new.age_work_browser_provider import AgeWorkBrowserProvider
from age_new.browser_command_broker import BrowserCommandBroker
from age_new.cua_driver_desktop_provider import (
    CuaDesktopProviderError,
    CuaDriverDesktopProvider,
    CuaDriverRefusal,
    _VALUE_SECRET,
)
from age_new.tool_registry import ToolRegistry

from age_new.agent_runtime import AgentRuntime
from age_new.artifacts import LocalFilesystemArtifactStorage
from age_new.context_compiler import (
    ContextBudget, ContextCompilationRequest, ContextCompiler, ContextLayer,
    ContextSegment, TokenCount,
)
from age_new.domain import (
    AcceptanceCriterion, AttemptId, ConversationId, CriterionVerification,
    Task, TaskContract, TaskId, TaskState, TabId, VerificationStatus,
    WorkflowId, WorkspaceId,
)
from age_new.domain.contexts import ContextAssembly
from age_new.domain.events import DomainEvent
from age_new.domain.graph import ScopeRef, ScopeType
from age_new.domain.ids import ContextAssemblyId, ContextQueryId, ModelId
from age_new.domain.resource_leases import ResourceAccessMode
from age_new.model_registry import (
    InferenceDispatcher, InferenceRequest, InferenceResponse, ModelCapability,
    ModelDescriptor, ModelModality, ModelRegistry, ProviderRegistry,
    ToolCallProposal,
)
from age_new.native_tool_calls import NativeToolCallCoordinator
from age_new.persistence import SQLiteDatabase
from age_new.policy_runtime import PolicyPrincipal, PolicyRules, PolicyRuntime
from age_new.resource_lease_manager import ResourceLeaseManager, ResourceLeaseRequest
from age_new.task_assignment import TaskAssignmentService
from age_new.task_leases import TaskLeaseManager
from age_new.task_supervisor import TaskSupervisor
from age_new.token_usage import TokenUsageRecord, TokenUsageSource
from age_new.tool_executor import ToolExecutionContext, ToolExecutor


REMOTE_SCHEMAS = {
    "list_windows": {"pid": {}, "on_screen_only": {}},
    "get_window_state": {
        key: {} for key in (
            "pid", "window_id", "session", "include_accessibility_tree",
            "include_screenshot", "max_elements", "max_depth", "max_dimension",
            "max_image_dimension", "tree_format", "timeout_ms",
        )
    },
    "click": {key: {} for key in (
        "target", "delivery_mode", "element_token", "session", "button", "count",
    )},
    "set_value": {key: {} for key in ("pid", "element_token", "session", "value")},
    "press_key": {key: {} for key in (
        "pid", "element_token", "session", "key", "modifiers", "delivery_mode", "scope",
    )},
    "start_session": {"session": {}},
    "end_session": {"session": {}},
}


class _FakeRuntime:
    def __init__(self, command, args, env):
        self.command = command
        self.args = args
        self.env = env
        self.calls = []
        self.count = 0
        self.text_value = ""
        self.last_key = ""
        self.set_value_effect = "confirmed"
        self.press_key_effect = "confirmed"
        self.snapshot_sequence = 0
        self.closed = False
        self.next_results = {}
        self.tools = [
            SimpleNamespace(name=name, input_schema={"type": "object", "properties": props})
            for name, props in REMOTE_SCHEMAS.items()
        ]
        self.manifest = Path(env["CUA_DRIVER_CAPABILITY_MANIFEST_FILE"]).read_text(encoding="utf-8")

    def list_tools(self):
        return self.tools

    def call_tool(self, name, arguments, *, timeout_seconds=None, cancellation_check=None):
        self.calls.append((name, dict(arguments)))
        if cancellation_check is not None and cancellation_check():
            raise InterruptedError("cancelled")
        if name in self.next_results:
            return self.next_results.pop(name)
        if name == "list_windows":
            return SimpleNamespace(is_error=False, structured_content={"windows": [{
                "pid": 1234, "window_id": 7, "title": "Fixture",
                "app_name": "Fixture", "is_on_screen": True,
            }]})
        if name in {"start_session", "end_session"}:
            return SimpleNamespace(is_error=False, structured_content={"session": arguments.get("session")})
        if name == "get_window_state":
            self.snapshot_sequence += 1
            elements = [
                {
                    "element_index": 0, "element_token": f"s1234abcd:{self.snapshot_sequence}",
                    "label": "Increment", "role": "button", "value": "",
                    "actions": ["click"], "enabled": True, "is_password": False,
                },
                {
                    "element_index": 1, "element_token": None,
                    "label": f"Count: {self.count}", "role": "text", "value": str(self.count),
                    "actions": [], "enabled": True, "is_password": False,
                },
                {
                    "element_index": 2, "element_token": None,
                    "label": "Password", "role": "text", "value": "do-not-expose",
                    "actions": [], "enabled": True, "is_password": True,
                },
                {
                    "element_index": 3, "element_token": "s1234abcd:99",
                    "label": "Password reset", "role": "button", "value": "",
                    "actions": ["click"], "enabled": True, "is_password": True,
                },
                {
                    "element_index": 4, "element_token": f"s1234abcd:{self.snapshot_sequence}",
                    "label": "Search", "role": "text field", "value": self.text_value,
                    "actions": ["set_value"], "enabled": True, "is_password": False,
                },
            ]
            return SimpleNamespace(is_error=False, structured_content={
                "title": "Fixture", "elements": elements,
                "observations": [
                    {"role": "label", "label": f"Count: {self.count}", "value": str(self.count)},
                    {"role": "text", "label": "Session token", "value": "Bearer abcdefghijklmnop"},
                    {"role": "text field", "label": "Search", "value": self.text_value},
                    {"role": "text", "label": "Last key", "value": self.last_key},
                ],
                "elements_complete": True, "degraded": False, "truncated": False,
            })
        if name == "click":
            self.assert_click_scope(arguments)
            self.count += 1
            return SimpleNamespace(is_error=False, structured_content={"effect": "confirmed"})
        if name == "set_value":
            assert arguments["pid"] == 1234
            assert arguments["session"]
            assert arguments["element_token"].startswith("s1234abcd:")
            assert "window_id" not in arguments
            self.text_value = arguments["value"]
            return SimpleNamespace(
                is_error=False,
                structured_content={"effect": self.set_value_effect, "readback": self.text_value},
            )
        if name == "press_key":
            assert arguments["pid"] == 1234
            assert arguments["session"]
            assert arguments["element_token"].startswith("s1234abcd:")
            assert arguments["scope"] == "window"
            assert arguments["delivery_mode"] == "background"
            assert "window_id" not in arguments
            self.last_key = "+".join([*arguments["modifiers"], arguments["key"]])
            return SimpleNamespace(is_error=False, structured_content={"effect": self.press_key_effect})
        raise AssertionError("unexpected remote tool " + name)

    @staticmethod
    def assert_click_scope(arguments):
        assert arguments["target"] == {"kind": "window", "pid": 1234, "window_id": 7}
        assert arguments["delivery_mode"] == "background"
        assert arguments["button"] == "left" and arguments["count"] == 1
        assert "x" not in arguments and "y" not in arguments

    def close(self):
        self.closed = True


class _CuaNativeE2EWordCounter:
    tokenizer_id = "cua-native-e2e-word-counter"

    def count_tokens(self, text: str) -> TokenCount:
        return TokenCount(len(text.split()), self.tokenizer_id, True)


class CuaDriverDesktopProviderTests(unittest.TestCase):
    def setUp(self):
        self.runtime_holder = {}
        def factory(command, args, env):
            runtime = _FakeRuntime(command, args, env)
            self.runtime_holder["runtime"] = runtime
            return runtime
        self.env_patch = patch.dict(os.environ, {
            "OPENAI_API_KEY": "must-not-be-inherited",
            "AWS_SECRET_ACCESS_KEY": "must-not-be-inherited",
        })
        self.env_patch.start()
        self.provider = CuaDriverDesktopProvider(
            allowed_executables=(sys.executable,),
            runtime_factory=factory,
            binary_path=sys.executable,
            expected_binary_sha256=sha256(Path(sys.executable).read_bytes()).hexdigest(),
        )
        self.runtime = self.runtime_holder["runtime"]
        self.process_identity = [os.path.normcase(str(Path(sys.executable).resolve())), None, 1234.5]
        self.provider._resolve_process_identity = lambda pid: tuple(self.process_identity)
        self.execution = ExecutionSessionId("cua-provider-test-execution")

    def tearDown(self):
        self.provider.close()
        self.env_patch.stop()

    def _invocation(self, tool, arguments, observation=None):
        return SimpleNamespace(
            tool_name=tool,
            arguments=arguments,
            execution_session_id=str(self.execution),
            resource_id=str(self.provider.resource_id(arguments)),
            deadline_at=datetime.now(timezone.utc) + timedelta(seconds=10),
            is_cancelled=lambda: False,
            observation_id=observation["observation_id"] if observation else None,
            observation_version=observation["revision"] if observation else None,
            observed_at=datetime.fromisoformat(observation["observed_at"]) if observation else None,
        )

    @contextmanager
    def _guard(self, entered, revalidate=None):
        if revalidate is not None:
            revalidate()
        entered.append(True)
        yield

    @unittest.skipUnless(os.environ.get("AGE_NEW_RUN_TOOL_SCHEMA_TESTS") == "1", "run in the dedicated tools-extra CI job")
    def test_bounded_manifest_and_local_tool_allowlist(self):
        self.assertEqual(self.runtime.args, ["mcp", "--direct", "--legacy-mcp", "--text-only"])
        self.assertEqual(self.runtime.env["CUA_DRIVER_PERMISSION_MODE"], "bounded")
        self.assertEqual(self.runtime.env["CUA_DRIVER_CAPABILITY_MANIFEST_APPROVED"], "1")
        self.assertEqual(self.runtime.env["CUA_TELEMETRY"], "0")
        self.assertEqual(self.runtime.env["DO_NOT_TRACK"], "1")
        self.assertTrue(self.runtime.env["CUA_HOME"].startswith(str(self.provider._tempdir.name)))
        self.assertNotIn("OPENAI_API_KEY", self.runtime.env)
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", self.runtime.env)
        self.assertIn("desktop:\n    display: false", self.runtime.manifest)
        self.assertIn("launch: false", self.runtime.manifest)
        self.assertIn("terminate: deny", self.runtime.manifest)
        self.assertIn("    - click\n", self.runtime.manifest)
        self.assertIn("    - set_value\n", self.runtime.manifest)
        self.assertIn("    - press_key\n", self.runtime.manifest)
        self.assertNotIn("list_apps", self.runtime.manifest)
        self.assertNotIn("type_text", self.runtime.manifest)
        self.assertNotIn("clipboard_read", self.runtime.manifest)
        self.assertNotIn("launch_app", self.runtime.manifest)

        registry = ToolRegistry()
        self.provider.register_tools(registry)
        snapshot = registry.freeze()
        for name in ("desktop_click_v1", "desktop_set_value_v1", "desktop_press_key_v1"):
            self.assertTrue(snapshot.resolve_tool(name).requires_approval)
            self.assertEqual(snapshot.resolve_tool(name).resource_kind, ResourceKind.DESKTOP)
        self.assertEqual(
            {definition.name for definition in snapshot.definitions},
            {"desktop_inspect_v1", "desktop_click_v1", "desktop_set_value_v1", "desktop_press_key_v1"},
        )

    def test_discovery_inspection_approved_click_and_independent_readback(self):
        windows = self.provider.discover_windows(1234)
        self.assertEqual(windows, [{"window_id": 7, "title": "Fixture", "app_name": "Fixture"}])
        session_id = self.provider.open_session(
            self.execution, pid=1234, window_id=7, session_id="a" * 32,
        )
        inspect_entered = []
        inspect_revalidated = []
        initial = self.provider.execute(
            self._invocation("desktop_inspect_v1", {"session_id": session_id}),
            before_side_effect=lambda: self.fail("inspection must revalidate through its resource guard"),
            side_effect_guard=lambda: self._guard(inspect_entered, lambda: inspect_revalidated.append(True)),
        )
        self.assertEqual(inspect_entered, [True])
        self.assertEqual(inspect_revalidated, [True])
        password = next(item for item in initial["elements"] if item["label"] == "Password")
        self.assertTrue(password["sensitive"])
        self.assertEqual(password["value"], "[REDACTED]")
        token_observation = next(item for item in initial["observations"] if item["label"] == "Session token")
        self.assertTrue(token_observation["sensitive"])
        self.assertEqual(token_observation["value"], "[REDACTED]")
        self.assertIsNone(password["target_ref"])
        sensitive_button = next(item for item in initial["elements"] if item["label"] == "Password reset")
        self.assertTrue(sensitive_button["sensitive"])
        self.assertIsNone(sensitive_button["target_ref"])
        with self.assertRaises(PermissionError):
            self.provider.execute(
                self._invocation("desktop_click_v1", {
                    "session_id": session_id,
                    "expected_revision": initial["revision"],
                    "expected_snapshot_hash": initial["snapshot_hash"],
                    "target_ref": "slot-4",
                }, initial),
                before_side_effect=lambda: self.fail("sensitive button reached policy boundary"),
                side_effect_guard=lambda: self.fail("sensitive button entered click guard"),
            )

        target = next(item for item in initial["elements"] if item["label"] == "Increment")
        args = {
            "session_id": session_id,
            "expected_revision": initial["revision"],
            "expected_snapshot_hash": initial["snapshot_hash"],
            "target_ref": target["target_ref"],
        }
        entered = []
        revalidated = []
        result = self.provider.execute(
            self._invocation("desktop_click_v1", args, initial),
            before_side_effect=lambda: self.fail("click revalidation is owned by the guard"),
            side_effect_guard=lambda: self._guard(entered, lambda: revalidated.append(True)),
        )
        self.assertEqual(entered, [True])
        self.assertEqual(revalidated, [True])
        click = next(call for call in self.runtime.calls if call[0] == "click")
        self.assertEqual(click[1]["element_token"], "s1234abcd:3")
        self.assertTrue(result["verified_change"])
        self.assertEqual(result["observation"]["revision"], 2)
        self.assertTrue(any(item["label"] == "Count: 1" for item in result["observation"]["elements"]))

        with self.assertRaisesRegex(RuntimeError, "trusted Task context"):
            self.provider.execute(
                self._invocation("desktop_click_v1", args, initial),
                before_side_effect=lambda: self.fail("stale click reached side-effect boundary"),
                side_effect_guard=lambda: self.fail("stale click entered guard"),
            )
        self.assertEqual(sum(name == "click" for name, _ in self.runtime.calls), 1)

    def test_structured_background_refusal_preserves_machine_readable_code(self):
        self.runtime.next_results["click"] = SimpleNamespace(
            is_error=True,
            structured_content={"code": "background_unavailable", "effect": "refused"},
        )
        with self.assertRaises(CuaDriverRefusal) as raised:
            self.provider._call("click", {})
        self.assertEqual(raised.exception.refusal_code, "background_unavailable")
        self.assertEqual(raised.exception.effect, "refused")
        self.assertEqual(raised.exception.dispatch_outcome, "not_dispatched")

    def test_nested_structured_refusal_is_supported_without_text_matching(self):
        self.runtime.next_results["click"] = SimpleNamespace(
            is_error=True,
            structured_content={
                "status": "refused",
                "refusal": {"code": "background_occluded", "message": "Not sent."},
            },
        )
        with self.assertRaises(CuaDriverRefusal) as raised:
            self.provider._call("click", {})
        self.assertEqual(raised.exception.refusal_code, "background_occluded")
        self.assertIsNone(raised.exception.effect)
        self.assertEqual(raised.exception.dispatch_outcome, "unknown")

    def test_permission_refusal_is_classified_but_never_marked_not_dispatched(self):
        self.runtime.next_results["click"] = SimpleNamespace(
            is_error=True,
            structured_content={"code": "permission_denied", "effect": "refused"},
        )
        with self.assertRaises(CuaDriverRefusal) as raised:
            self.provider._call("click", {})
        self.assertEqual(raised.exception.refusal_code, "permission_denied")
        self.assertEqual(raised.exception.dispatch_outcome, "not_dispatched")

    def test_partial_or_unstructured_error_never_claims_no_dispatch(self):
        self.runtime.next_results["click"] = SimpleNamespace(
            is_error=True,
            structured_content={"code": "background_unavailable", "effect": "partial"},
        )
        with self.assertRaises(CuaDriverRefusal) as raised:
            self.provider._call("click", {})
        self.assertEqual(raised.exception.dispatch_outcome, "unknown")

        self.runtime.next_results["click"] = SimpleNamespace(
            is_error=True, structured_content=None,
        )
        with self.assertRaisesRegex(CuaDesktopProviderError, "isError=true"):
            self.provider._call("click", {})

    def test_approved_set_value_is_read_back_then_redacted_from_evidence(self):
        self.provider.discover_windows(1234)
        session_id = self.provider.open_session(
            self.execution, pid=1234, window_id=7, session_id="d" * 32,
        )
        initial = self.provider.execute(
            self._invocation("desktop_inspect_v1", {"session_id": session_id}),
            before_side_effect=lambda: None,
            side_effect_guard=lambda: self._guard([]),
        )
        target = next(item for item in initial["elements"] if item["label"] == "Search")
        value = "search-query-42"
        args = {
            "session_id": session_id,
            "expected_revision": initial["revision"],
            "expected_snapshot_hash": initial["snapshot_hash"],
            "target_ref": target["target_ref"],
            "value": value,
        }
        entered = []
        result = self.provider.execute(
            self._invocation("desktop_set_value_v1", args, initial),
            before_side_effect=lambda: self.fail("set_value revalidation is owned by the guard"),
            side_effect_guard=lambda: self._guard(entered),
        )
        self.assertEqual(entered, [True])
        self.assertEqual(self.runtime.text_value, value)
        self.assertEqual(result["status"], "verified")
        self.assertTrue(result["verified_value"])
        self.assertEqual(result["value_length"], len(value))
        self.assertNotIn(value, json.dumps(result))
        field = next(item for item in result["observation"]["elements"] if item["label"] == "Search")
        self.assertEqual(field["value"], "[REDACTED]")
        self.assertTrue(field["value_redacted"])
        self.assertIsNotNone(field["target_ref"])
        passive = next(item for item in result["observation"]["observations"] if item["label"] == "Search")
        self.assertEqual(passive["value"], "[REDACTED]")
        self.assertTrue(passive["value_redacted"])
        remote = next(call for call in self.runtime.calls if call[0] == "set_value")[1]
        self.assertEqual(remote["value"], value)
        self.assertEqual(remote["pid"], 1234)
        self.assertNotIn("window_id", remote)
        self.assertNotIn("delivery_mode", remote)

    def test_set_value_unknown_outcome_redacts_value_and_never_retries(self):
        self.provider.discover_windows(1234)
        session_id = self.provider.open_session(
            self.execution, pid=1234, window_id=7, session_id="e" * 32,
        )
        initial = self.provider.execute(
            self._invocation("desktop_inspect_v1", {"session_id": session_id}),
            before_side_effect=lambda: None,
            side_effect_guard=lambda: self._guard([]),
        )
        target = next(item for item in initial["elements"] if item["label"] == "Search")
        self.runtime.set_value_effect = "unverifiable"
        value = "uncertain-value"
        args = {
            "session_id": session_id,
            "expected_revision": initial["revision"],
            "expected_snapshot_hash": initial["snapshot_hash"],
            "target_ref": target["target_ref"],
            "value": value,
        }
        with self.assertRaisesRegex(RuntimeError, "outcome is unknown"):
            self.provider.execute(
                self._invocation("desktop_set_value_v1", args, initial),
                before_side_effect=lambda: None,
                side_effect_guard=lambda: self._guard([]),
            )
        self.assertEqual(sum(name == "set_value" for name, _ in self.runtime.calls), 1)
        current = self.provider._sessions[session_id].current
        field = next(item for item in current.payload["elements"] if item["label"] == "Search")
        self.assertEqual(field["value"], "[REDACTED]")
        self.assertNotIn(value, json.dumps(current.payload))

    def test_window_scoped_press_key_maps_primary_and_rejects_exit_shortcuts(self):
        self.provider.discover_windows(1234)
        session_id = self.provider.open_session(
            self.execution, pid=1234, window_id=7, session_id="f" * 32,
        )
        initial = self.provider.execute(
            self._invocation("desktop_inspect_v1", {"session_id": session_id}),
            before_side_effect=lambda: None,
            side_effect_guard=lambda: self._guard([]),
        )
        target = next(item for item in initial["elements"] if item["label"] == "Search")
        args = {
            "session_id": session_id,
            "expected_revision": initial["revision"],
            "expected_snapshot_hash": initial["snapshot_hash"],
            "target_ref": target["target_ref"],
            "key": "enter",
            "modifiers": ("primary",),
        }
        result = self.provider.execute(
            self._invocation("desktop_press_key_v1", args, initial),
            before_side_effect=lambda: None,
            side_effect_guard=lambda: self._guard([]),
        )
        self.assertEqual(result["status"], "dispatched")
        self.assertEqual(result["driver_effect"], "confirmed")
        remote = next(call for call in self.runtime.calls if call[0] == "press_key")[1]
        self.assertEqual(remote["scope"], "window")
        self.assertEqual(remote["delivery_mode"], "background")
        self.assertEqual(remote["modifiers"], ["ctrl"])
        self.assertEqual(remote["key"], "enter")
        self.assertNotIn("window_id", remote)
        self.assertEqual(self.runtime.last_key, "ctrl+enter")

        current = self.provider._sessions[session_id].current
        field = next(item for item in current.payload["elements"] if item["label"] == "Search")
        self.assertEqual(field["value"], "[REDACTED]")
        dangerous = {
            "session_id": session_id,
            "expected_revision": current.revision,
            "expected_snapshot_hash": current.snapshot_hash,
            "target_ref": target["target_ref"],
            "key": "w",
            "modifiers": ["primary"],
        }
        with self.assertRaisesRegex(PermissionError, "exit shortcuts"):
            self.provider.execute(
                self._invocation("desktop_press_key_v1", dangerous, {
                    "observation_id": f"{session_id}:{current.sequence}",
                    "revision": current.revision,
                    "observed_at": current.observed_at.isoformat(),
                }),
                before_side_effect=lambda: self.fail("blocked shortcut reached side-effect boundary"),
                side_effect_guard=lambda: self.fail("blocked shortcut entered guard"),
            )
        self.assertEqual(sum(name == "press_key" for name, _ in self.runtime.calls), 1)

    def test_secret_patterns_and_macos_bundle_identifiers(self):
        for secret in (
            "Bearer abcdefghijklmnop",
            "sk-abcdefghijklmnopqrst",
            "ghp_abcdefghijklmnopqrst",
            "github_pat_abcdefghijklmnopqrst",
        ):
            with self.subTest(secret_prefix=secret.split("_", 1)[0].split(" ", 1)[0]):
                self.assertIsNotNone(_VALUE_SECRET.search(secret))
        self.assertEqual(
            CuaDriverDesktopProvider._validate_bundle_id("com.example.app"),
            "com.example.app",
        )
        for invalid in ("com", "com..example", ".com.example", "com.example."):
            with self.subTest(bundle_id=invalid):
                with self.assertRaises(ValueError):
                    CuaDriverDesktopProvider._validate_bundle_id(invalid)

    def test_multiple_logical_sessions_share_one_physical_window_resource(self):
        self.assertEqual(len(self.provider.discover_windows(1234)), 1)
        first = self.provider.open_session(
            self.execution, pid=1234, window_id=7, session_id="a" * 32,
        )
        second = self.provider.open_session(
            self.execution, pid=1234, window_id=7, session_id="b" * 32,
        )
        self.assertNotEqual(first, second)
        self.assertEqual(
            self.provider.resource_id({"session_id": first}),
            self.provider.resource_id({"session_id": second}),
        )
        self.assertNotEqual(
            self.provider.resource_id({"session_id": first}),
            CHROMIUM_BROWSER_RESOURCE_ID,
        )

    def test_chromium_window_shares_exclusive_resource_with_age_work(self):
        self.process_identity[:] = [
            "/opt/google/chrome/chrome", "com.google.Chrome", 1234.5,
        ]
        self.provider.discover_windows(1234)
        session_id = self.provider.open_session(
            self.execution, pid=1234, window_id=7, session_id="c" * 32,
        )
        age_work = AgeWorkBrowserProvider(
            BrowserCommandBroker(), allowed_origins=("https://example.test",),
        )
        self.assertEqual(
            self.provider.resource_id({"session_id": session_id}),
            age_work.resource_id({"tab_id": "chrome-tab-21"}),
        )
        self.assertEqual(
            self.provider.resource_id({"session_id": session_id}),
            CHROMIUM_BROWSER_RESOURCE_ID,
        )
        self.assertIs(self.provider.resource_kind, ResourceKind.DESKTOP)
        self.assertIs(age_work.resource_kind, ResourceKind.DESKTOP)

    @unittest.skipUnless(
        os.environ.get("AGE_NEW_RUN_TOOL_SCHEMA_TESTS") == "1",
        "run in dedicated CUA desktop validation CI",
    )
    def test_native_model_tool_call_executes_cua_click_through_policy_and_task_lifecycle(self):
        now = datetime.now(timezone.utc)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            database = SQLiteDatabase(root / "cua-native-e2e.sqlite3")
            database.initialize()
            workspace_id = WorkspaceId("workspace-cua-native-e2e")
            task_id = TaskId("task-cua-native-e2e")
            agent = AgentRuntime(database).ensure_primary_agent(
                workspace_id,
                TabId("tab-cua-native-e2e"),
                ConversationId("conversation-cua-native-e2e"),
            )
            task = Task(
                TaskContract(
                    task_id=task_id,
                    workspace_id=workspace_id,
                    goal="Execute one explicitly approved desktop click",
                    scope="One CUA desktop window and its current observation",
                    acceptance_criteria=(AcceptanceCriterion(
                        "desktop-click-verified",
                        "The approved click changes the observed desktop state",
                        ("driver-effect-confirmed", "post-action-observation-verified"),
                    ),),
                    permissions=("desktop.inspect", "desktop.click"),
                ),
                workflow_id=WorkflowId("workflow-cua-native-e2e"),
                created_at=now,
                updated_at=now,
            )
            with database.transaction() as unit:
                unit.create_task(task, DomainEvent.now(
                    event_type="task.created", sequence=1,
                    payload={"state": task.state.value},
                    workspace_id=workspace_id, task_id=task_id,
                ))
                for state in (TaskState.PLANNED, TaskState.READY):
                    current = unit.get_task(task_id)
                    updated = current.task.transition(state, at=now)
                    unit.update_task(updated, DomainEvent.now(
                        event_type="task.state_changed",
                        sequence=unit.next_task_event_sequence(task_id),
                        payload={"state": updated.state.value},
                        workspace_id=workspace_id, task_id=task_id,
                    ), expected_version=current.version)

            assignment = TaskAssignmentService(database).assign(
                task_id,
                agent.agent.contract.agent_id,
                AttemptId("attempt-cua-native-e2e"),
                self.execution,
                lease_ttl_seconds=180,
            )
            task_lease = assignment.lease.lease
            self.provider.discover_windows(1234)
            session_id = self.provider.open_session(
                self.execution, pid=1234, window_id=7, session_id="d" * 32,
            )
            resource_manager = ResourceLeaseManager(database)
            resource = resource_manager.acquire(
                task_id,
                task_lease.agent_id,
                task_lease.attempt_id,
                task_lease.execution_session_id,
                task_lease.lease_id,
                task_lease.fencing_token,
                ResourceLeaseRequest(
                    self.provider.resource_id({"session_id": session_id}),
                    ResourceKind.DESKTOP,
                    ResourceAccessMode.EXCLUSIVE,
                ),
                ttl_seconds=180,
            )
            running_at = datetime.now(timezone.utc)
            with database.transaction() as unit:
                current = unit.get_task(task_id)
                running = current.task.transition(TaskState.RUNNING, at=running_at)
                unit.update_task(running, DomainEvent.now(
                    event_type="task.state_changed",
                    sequence=unit.next_task_event_sequence(task_id),
                    payload={"state": running.state.value},
                    workspace_id=workspace_id, task_id=task_id,
                    agent_id=task_lease.agent_id,
                    execution_session_id=self.execution,
                ), expected_version=current.version,
                   lease_id=task_lease.lease_id,
                   fencing_token=task_lease.fencing_token,
                   lease_now=running_at)

            registry = ToolRegistry()
            self.provider.register_tools(registry)
            snapshot = registry.freeze()
            policy = PolicyRuntime(
                PolicyRules(
                    policy_version="cua-native-e2e-policy-v1",
                    allowed_capabilities=frozenset({"desktop.inspect", "desktop.click"}),
                    allowed_origins=frozenset(),
                    max_observation_age_seconds=30,
                    max_decision_age_seconds=10,
                ),
                approval_verifier=lambda reference, _request: (
                    reference == "cua-native-e2e-explicit-approval"
                ),
            )
            principal = PolicyPrincipal(
                principal_id="cua-native-e2e-principal",
                workspace_id=str(workspace_id),
                capabilities=frozenset({"desktop.inspect", "desktop.click"}),
                resource_scopes=frozenset({f"workspace:{workspace_id}"}),
            )
            executor = ToolExecutor(
                snapshot,
                policy,
                TaskLeaseManager(database),
                resource_manager,
                database,
                LocalFilesystemArtifactStorage(
                    root / "artifacts", max_bytes=2_000_000,
                ),
            )
            base_context = ToolExecutionContext(
                principal=principal,
                task_lease_id=task_lease.lease_id,
                task_fencing_token=task_lease.fencing_token,
                resource_lease_id=resource.lease.lease_id,
                resource_fencing_token=resource.lease.fencing_token,
            )
            inspect_result = executor.execute(
                ToolCallProposal(
                    "cua-native-e2e-inspect-call",
                    "desktop_inspect_v1",
                    json.dumps({"session_id": session_id}, sort_keys=True, separators=(",", ":")),
                ),
                base_context,
                idempotency_key="cua-native-e2e-inspect-idempotency",
            )
            self.assertEqual(inspect_result.status.value, "succeeded")
            observation = inspect_result.result
            button = next(
                item for item in observation["elements"]
                if item["label"] == "Increment" and item.get("target_ref")
            )

            click_context = ToolExecutionContext(
                principal=principal,
                task_lease_id=task_lease.lease_id,
                task_fencing_token=task_lease.fencing_token,
                resource_lease_id=resource.lease.lease_id,
                resource_fencing_token=resource.lease.fencing_token,
                approval_reference="cua-native-e2e-explicit-approval",
                observation_id=observation["observation_id"],
                observation_version=observation["revision"],
                observed_at=datetime.fromisoformat(observation["observed_at"]),
            )

            model_id = ModelId("cua-native-e2e-model")
            descriptor = ModelDescriptor(
                model_id=model_id,
                provider_ref="cua-native-e2e-provider",
                provider_model_ref="cua-deterministic-desktop-model",
                context_window_tokens=2048,
                max_output_tokens=128,
                tokenizer_id="cua-native-e2e-word-counter",
                capabilities=(ModelCapability.TEXT_GENERATION, ModelCapability.TOOL_CALLING),
                input_modalities=(ModelModality.TEXT,),
                output_modalities=(ModelModality.TEXT,),
            )

            class LocalModelFixture:
                provider_ref = "cua-native-e2e-provider"

                def __init__(self):
                    self.calls = []

                def generate(self, selected_model, request):
                    self.calls.append(request.request_ref)
                    if not request.tool_history:
                        proposal = ToolCallProposal(
                            "cua-native-e2e-click-call",
                            "desktop_click_v1",
                            json.dumps({
                                "session_id": session_id,
                                "expected_revision": observation["revision"],
                                "expected_snapshot_hash": observation["snapshot_hash"],
                                "target_ref": button["target_ref"],
                            }, sort_keys=True, separators=(",", ":")),
                        )
                        finish_reason = "tool_calls"
                        output_text = "The approved desktop click was executed."
                        tool_calls = (proposal,)
                    else:
                        finish_reason = "stop"
                        output_text = "The desktop click was verified."
                        tool_calls = ()
                    usage = TokenUsageRecord(
                        request_ref=request.request_ref,
                        provider_ref=self.provider_ref,
                        model_ref=selected_model.provider_model_ref,
                        input_tokens=request.context.input_tokens,
                        output_tokens=8,
                        total_tokens=request.context.input_tokens + 8,
                        source=TokenUsageSource.PROVIDER_REPORTED,
                        observed_at=datetime.now(timezone.utc),
                    )
                    return InferenceResponse(
                        request_ref=request.request_ref,
                        provider_ref=self.provider_ref,
                        model_ref=selected_model.provider_model_ref,
                        output_text=output_text,
                        finish_reason=finish_reason,
                        usage=usage,
                        tool_calls=tool_calls,
                    )

            local_model = LocalModelFixture()
            models = ModelRegistry()
            models.register(descriptor)
            providers = ProviderRegistry()
            providers.register(local_model)
            dispatcher = InferenceDispatcher(models, providers)
            scope = ScopeRef(ScopeType.WORKSPACE, workspace_id)
            assembly = ContextAssembly(
                assembly_id=ContextAssemblyId("cua-native-e2e-assembly"),
                query_id=ContextQueryId("cua-native-e2e-query"),
                scopes=(scope,),
                facts=(),
                snapshot_version="cua-native-e2e-v1",
                assembled_at=now,
                complete=True,
            )
            compilation_request = ContextCompilationRequest(
                assembly,
                ContextBudget(2048, 128, 16),
                (ContextSegment(
                    "task-goal",
                    ContextLayer.TASK,
                    "Execute and verify one approved desktop click.",
                    required=True,
                ),),
            )
            counter = _CuaNativeE2EWordCounter()
            compiled_context = ContextCompiler().compile(compilation_request, counter)
            inference_request = InferenceRequest(
                request_ref="cua-native-e2e-request",
                model_id=model_id,
                context=compiled_context,
                max_output_tokens=128,
                required_capabilities=(
                    ModelCapability.TEXT_GENERATION,
                    ModelCapability.TOOL_CALLING,
                ),
                tools=snapshot.definitions,
            )
            coordinator = NativeToolCallCoordinator(
                executor,
                ContextCompiler(),
                max_calls_per_response=1,
                max_rounds=2,
                max_total_calls=1,
            )
            run = coordinator.run(
                dispatcher,
                inference_request,
                compilation_request,
                counter,
                lambda _proposal: click_context,
                request_ref_factory=lambda _previous, index: (
                    f"cua-native-e2e-followup-{index}"
                ),
            )
            self.assertEqual(len(local_model.calls), 2)
            self.assertEqual(len(run.tool_rounds), 1)
            tool_result = run.tool_rounds[0].tool_results[0]
            self.assertEqual(tool_result.name, "desktop_click_v1")
            self.assertEqual(tool_result.status.value, "succeeded")
            self.assertEqual(run.final_response.output_text, "The desktop click was verified.")
            self.assertEqual(self.runtime.count, 1)
            click_evidence = json.loads(tool_result.output_json)["result"]
            self.assertTrue(click_evidence["verified_change"])
            self.assertEqual(click_evidence["driver_effect"], "confirmed")
            self.assertTrue(click_evidence["evidence_ref"].startswith("cua-observation:"))

            verified_at = datetime.now(timezone.utc)
            verification = CriterionVerification(
                criterion_id="desktop-click-verified",
                status=VerificationStatus.PASSED,
                evidence_refs=(
                    f"operation:{inspect_result.operation_id}",
                    inspect_result.result_ref,
                    tool_result.result_ref,
                    click_evidence["evidence_ref"],
                ),
                verifier_id="cua-native-e2e-independent-verifier",
                checked_at=verified_at,
            )
            with database.transaction() as unit:
                current = unit.get_task(task_id)
                verified = current.task.with_verification(verification)
                verified = verified.reconcile_side_effects()
                succeeded = verified.transition(TaskState.SUCCEEDED, at=verified_at)
                terminal_event = DomainEvent.now(
                    event_type="task.state_changed",
                    sequence=unit.next_task_event_sequence(task_id),
                    payload={
                        "state": succeeded.state.value,
                        "verification_status": succeeded.verification_status.value,
                        "side_effects_reconciled": succeeded.side_effects_reconciled,
                    },
                    workspace_id=workspace_id, task_id=task_id,
                    agent_id=task_lease.agent_id,
                    execution_session_id=self.execution,
                )
                unit.update_task(
                    succeeded, terminal_event, expected_version=current.version,
                    lease_id=task_lease.lease_id,
                    fencing_token=task_lease.fencing_token,
                    lease_now=verified_at,
                )
            released = TaskLeaseManager(database).release(
                task_lease.lease_id, task_lease.fencing_token,
            )
            self.assertEqual(released.lease.status.value, "revoked")
            decision = TaskSupervisor(database).handle_event(terminal_event.event_id)
            self.assertEqual(decision.decision.action.value, "terminal")
            with database.transaction() as unit:
                final_task = unit.get_task(task_id)
                final_agent = unit.get_agent(agent.agent.contract.agent_id)
                final_task_lease = unit.get_task_lease(task_lease.lease_id)
                final_resource_lease = unit.get_resource_lease(resource.lease.lease_id)
            self.assertIs(final_task.task.state, TaskState.SUCCEEDED)
            self.assertIs(final_task.task.verification_status, VerificationStatus.PASSED)
            self.assertTrue(final_task.task.side_effects_reconciled)
            self.assertEqual(final_agent.agent.state.value, "dormant")
            self.assertEqual(final_task_lease.lease.status.value, "revoked")
            self.assertEqual(final_resource_lease.lease.status.value, "revoked")

    def test_provider_close_bounds_total_session_cleanup_and_closes_runtime(self):
        self.provider.discover_windows(1234)
        first = self.provider.open_session(
            self.execution, pid=1234, window_id=7, session_id="1" * 32,
        )
        second = self.provider.open_session(
            self.execution, pid=1234, window_id=7, session_id="2" * 32,
        )
        sessions = (self.provider._sessions[first], self.provider._sessions[second])
        cleanup_time = [0.0]
        end_session_timeouts = []

        def stalled_end_session(name, arguments, *, timeout_seconds=None, cancellation_check=None):
            if name == "end_session":
                end_session_timeouts.append(timeout_seconds)
                cleanup_time[0] += timeout_seconds
                raise TimeoutError("fixture simulates a stalled remote cleanup")
            return self.runtime.call_tool(
                name, arguments, timeout_seconds=timeout_seconds,
                cancellation_check=cancellation_check,
            )

        self.runtime.call_tool = stalled_end_session
        with patch(
            "age_new.cua_driver_desktop_provider.time.monotonic",
            side_effect=lambda: cleanup_time[0],
        ):
            self.provider.close()

        self.assertEqual(len(end_session_timeouts), 1)
        self.assertLessEqual(sum(end_session_timeouts), self.provider.action_timeout_seconds)
        self.assertTrue(self.runtime.closed)
        self.assertTrue(all(session.closed for session in sessions))
        self.assertEqual(self.provider._sessions, {})

    def test_closed_provider_rejects_new_desktop_sessions(self):
        self.provider.close()
        with self.assertRaisesRegex(CuaDesktopProviderError, "provider is closed"):
            self.provider.open_session(self.execution, pid=1234, window_id=7)

    def test_macos_bundle_id_is_read_from_the_application_info_plist(self):
        with tempfile.TemporaryDirectory(prefix="age-new-cua-bundle-") as root:
            app = Path(root) / "Example.app"
            executable = app / "Contents" / "MacOS" / "Example"
            executable.parent.mkdir(parents=True)
            executable.write_text("fixture", encoding="utf-8")
            info = app / "Contents" / "Info.plist"
            with info.open("wb") as stream:
                plistlib.dump({"CFBundleIdentifier": "com.example.app"}, stream)
            with patch("age_new.cua_driver_desktop_provider.platform.system", return_value="Darwin"):
                self.assertEqual(
                    CuaDriverDesktopProvider._bundle_id_for_executable(str(executable)),
                    "com.example.app",
                )

    def test_unapproved_process_and_pid_reuse_are_rejected(self):
        with self.assertRaises(PermissionError):
            self.provider.open_session(self.execution, pid=5678, window_id=7)
        self.assertEqual(len(self.provider.discover_windows(1234)), 1)
        self.process_identity[2] = 1235.5
        with self.assertRaisesRegex(PermissionError, "PID was reused"):
            self.provider.open_session(self.execution, pid=1234, window_id=7)


if __name__ == "__main__":
    unittest.main()
