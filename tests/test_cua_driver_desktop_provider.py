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
from age_new.tool_executor import ToolExecutionNotDispatched, ToolExecutionOutcomeUnknown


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
        self.fail_readback_after_click = False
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
            result = self.next_results.pop(name)
            if isinstance(result, BaseException):
                raise result
            return result
        if name == "list_windows":
            return SimpleNamespace(is_error=False, structured_content={"windows": [{
                "pid": 1234, "window_id": 7, "title": "Fixture",
                "app_name": "Fixture", "is_on_screen": True,
            }]})
        if name in {"start_session", "end_session"}:
            return SimpleNamespace(is_error=False, structured_content={"session": arguments.get("session")})
        if name == "get_window_state":
            if self.fail_readback_after_click and self.count > 0:
                raise RuntimeError("fixture_readback_unavailable_after_click")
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

    def test_click_readback_loss_after_dispatch_is_unknown_and_not_replayed(self):
        self.provider.discover_windows(1234)
        session_id = self.provider.open_session(
            self.execution, pid=1234, window_id=7, session_id="b" * 32,
        )
        initial = self.provider.execute(
            self._invocation("desktop_inspect_v1", {"session_id": session_id}),
            before_side_effect=lambda: None,
            side_effect_guard=lambda: self._guard([]),
        )
        target = next(item for item in initial["elements"] if item["label"] == "Increment")
        self.runtime.fail_readback_after_click = True
        args = {
            "session_id": session_id,
            "expected_revision": initial["revision"],
            "expected_snapshot_hash": initial["snapshot_hash"],
            "target_ref": target["target_ref"],
        }
        invocation = self._invocation("desktop_click_v1", args, initial)
        with self.assertRaises(ToolExecutionOutcomeUnknown) as raised:
            self.provider.execute(
                invocation,
                before_side_effect=lambda: self.fail("click dispatch guard owns preflight"),
                side_effect_guard=lambda: self._guard([]),
            )
        self.assertEqual(raised.exception.error_code, "cua_click_readback_unavailable")
        self.assertEqual(self.runtime.count, 1)
        self.assertEqual(sum(name == "click" for name, _ in self.runtime.calls), 1)

    def test_click_refusal_proves_not_dispatched(self):
        self.provider.discover_windows(1234)
        session_id = self.provider.open_session(
            self.execution, pid=1234, window_id=7, session_id="c" * 32,
        )
        initial = self.provider.execute(
            self._invocation("desktop_inspect_v1", {"session_id": session_id}),
            before_side_effect=lambda: None,
            side_effect_guard=lambda: self._guard([]),
        )
        target = next(item for item in initial["elements"] if item["label"] == "Increment")
        self.runtime.next_results["click"] = SimpleNamespace(
            is_error=True,
            structured_content={"code": "background_unavailable", "effect": "refused"},
        )
        args = {
            "session_id": session_id,
            "expected_revision": initial["revision"],
            "expected_snapshot_hash": initial["snapshot_hash"],
            "target_ref": target["target_ref"],
        }
        with self.assertRaises(ToolExecutionNotDispatched) as raised:
            self.provider.execute(
                self._invocation("desktop_click_v1", args, initial),
                before_side_effect=lambda: self.fail("refusal must not reach dispatch guard"),
                side_effect_guard=lambda: self._guard([]),
            )
        self.assertEqual(raised.exception.error_code, "cua_click_refused_before_dispatch")
        self.assertEqual(self.runtime.count, 0)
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
        with self.assertRaises(ToolExecutionOutcomeUnknown) as raised:
            self.provider.execute(
                self._invocation("desktop_set_value_v1", args, initial),
                before_side_effect=lambda: None,
                side_effect_guard=lambda: self._guard([]),
            )
        self.assertEqual(raised.exception.error_code, "cua_set_value_effect_not_verified")
        self.assertEqual(sum(name == "set_value" for name, _ in self.runtime.calls), 1)
        current = self.provider._sessions[session_id].current
        field = next(item for item in current.payload["elements"] if item["label"] == "Search")
        self.assertEqual(field["value"], "[REDACTED]")
        self.assertNotIn(value, json.dumps(current.payload))

    def test_ambiguous_transport_failure_invalidates_all_desktop_sessions(self):
        self.provider.discover_windows(1234)
        first = self.provider.open_session(
            self.execution, pid=1234, window_id=7, session_id="1" * 32,
        )
        second = self.provider.open_session(
            self.execution, pid=1234, window_id=7, session_id="2" * 32,
        )
        initial = self.provider.execute(
            self._invocation("desktop_inspect_v1", {"session_id": first}),
            before_side_effect=lambda: None,
            side_effect_guard=lambda: self._guard([]),
        )
        target = next(item for item in initial["elements"] if item["label"] == "Increment")
        arguments = {
            "session_id": first,
            "expected_revision": initial["revision"],
            "expected_snapshot_hash": initial["snapshot_hash"],
            "target_ref": target["target_ref"],
        }
        self.runtime.next_results["click"] = TimeoutError(
            "MCP tool call timed out; remote outcome may be unknown",
        )
        with self.assertRaises(ToolExecutionOutcomeUnknown) as raised:
            self.provider.execute(
                self._invocation("desktop_click_v1", arguments, initial),
                before_side_effect=lambda: None,
                side_effect_guard=lambda: self._guard([]),
            )

        self.assertEqual(raised.exception.error_code, "cua_click_dispatch_or_result_unknown")
        self.assertTrue(self.provider._failed)
        self.assertTrue(self.provider._sessions[first].closed)
        self.assertTrue(self.provider._sessions[second].closed)
        self.assertIsNone(self.provider._sessions[first].current)
        self.assertIsNone(self.provider._sessions[second].current)
        self.assertEqual(sum(name == "click" for name, _ in self.runtime.calls), 1)
        with self.assertRaisesRegex(CuaDesktopProviderError, "desktop session is closed"):
            self.provider.execute(
                self._invocation("desktop_inspect_v1", {"session_id": second}),
                before_side_effect=lambda: None,
                side_effect_guard=lambda: self._guard([]),
            )
        with self.assertRaisesRegex(CuaDesktopProviderError, "desktop provider is unavailable"):
            self.provider.open_session(
                self.execution, pid=1234, window_id=7, session_id="3" * 32,
            )
        self.assertEqual(sum(name == "click" for name, _ in self.runtime.calls), 1)

    def test_connection_disconnect_invalidates_all_desktop_sessions(self):
        self.provider.discover_windows(1234)
        first = self.provider.open_session(
            self.execution, pid=1234, window_id=7, session_id="1" * 32,
        )
        second = self.provider.open_session(
            self.execution, pid=1234, window_id=7, session_id="2" * 32,
        )
        initial = self.provider.execute(
            self._invocation("desktop_inspect_v1", {"session_id": first}),
            before_side_effect=lambda: None,
            side_effect_guard=lambda: self._guard([]),
        )
        target = next(item for item in initial["elements"] if item["label"] == "Increment")
        arguments = {
            "session_id": first,
            "expected_revision": initial["revision"],
            "expected_snapshot_hash": initial["snapshot_hash"],
            "target_ref": target["target_ref"],
        }
        self.runtime.next_results["click"] = ConnectionError(
            "MCP transport disconnected; remote outcome may be unknown",
        )
        with self.assertRaises(ToolExecutionOutcomeUnknown) as raised:
            self.provider.execute(
                self._invocation("desktop_click_v1", arguments, initial),
                before_side_effect=lambda: None,
                side_effect_guard=lambda: self._guard([]),
            )

        self.assertEqual(raised.exception.error_code, "cua_click_dispatch_or_result_unknown")
        self.assertTrue(self.provider._failed)
        self.assertTrue(self.provider._sessions[first].closed)
        self.assertTrue(self.provider._sessions[second].closed)
        self.assertIsNone(self.provider._sessions[first].current)
        self.assertIsNone(self.provider._sessions[second].current)
        self.assertEqual(sum(name == "click" for name, _ in self.runtime.calls), 1)
        with self.assertRaisesRegex(CuaDesktopProviderError, "desktop session is closed"):
            self.provider.execute(
                self._invocation("desktop_inspect_v1", {"session_id": second}),
                before_side_effect=lambda: None,
                side_effect_guard=lambda: self._guard([]),
            )
        with self.assertRaisesRegex(CuaDesktopProviderError, "desktop provider is unavailable"):
            self.provider.open_session(
                self.execution, pid=1234, window_id=7, session_id="3" * 32,
            )
        self.assertEqual(sum(name == "click" for name, _ in self.runtime.calls), 1)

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
