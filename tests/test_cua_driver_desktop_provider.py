"""Cua Driver adapter contract tests using a deterministic typed SDK double."""
from contextlib import contextmanager
import os
from datetime import datetime, timedelta, timezone
from types import ModuleType, SimpleNamespace
import sys
import unittest

from age_new.domain.ids import ExecutionSessionId
from age_new.cua_driver_desktop_provider import CuaDriverDesktopProvider, DesktopAppScope
from age_new.tool_registry import ToolRegistry


class _Input:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class _FakeDriver:
    def __init__(self):
        self.count = 0
        self.started = set()
        self.clicked_tokens = []
        self.last_window_input = None

    async def start_session(self, value):
        self.started.add(value.session)

    async def end_session(self, value):
        self.started.discard(value.session)

    async def shutdown(self):
        return None

    async def list_windows(self, value):
        return SimpleNamespace(windows=[SimpleNamespace(window_id=7, title="Fixture")])

    async def get_window_state(self, value):
        self.last_window_input = value
        elements = [
            SimpleNamespace(element_token="token-increment", label="Increment", role="button", value=""),
            SimpleNamespace(element_token="token-count", label="Count", role="text", value=str(self.count)),
            SimpleNamespace(element_token="token-password", label="Password", role="text", value="secret-value"),
            SimpleNamespace(element_token="token-bearer", label="Status", role="text", value="Bearer abcdefghijklmnop"),
        ]
        return SimpleNamespace(
            is_error=False, degraded=False, truncated=False, title="Fixture", elements=elements,
        )

    async def click(self, value):
        self.clicked_tokens.append(value.position.element_token)
        self.count += 1
        return SimpleNamespace(effect="confirmed")


class _CuaDriver:
    instance = None
    options = None
    manifest = None

    @classmethod
    def create_configured(cls, options):
        cls.options = options
        with open(options.authorization.compatibility_bounded_manifest_path, encoding="utf-8") as stream:
            cls.manifest = stream.read()
        cls.instance = _FakeDriver()
        return cls.instance


class CuaDriverDesktopProviderTests(unittest.TestCase):
    def setUp(self):
        self.module = ModuleType("cua_driver")
        self.module.ActionTarget = SimpleNamespace(WINDOW=lambda **kw: SimpleNamespace(**kw))
        self.module.ClickButton = SimpleNamespace(LEFT="left")
        self.module.ClickInput = _Input
        self.module.ClickPosition = SimpleNamespace(ELEMENT=lambda **kw: SimpleNamespace(**kw))
        self.module.CuaDriver = _CuaDriver
        self.module.ConfiguredDriverOptions = _Input
        self.module.RuntimeAuthorizationOptions = _Input
        self.module.SessionPermissionMode = SimpleNamespace(BOUNDED="bounded")
        self.module.EndSessionInput = _Input
        self.module.GetWindowStateInput = _Input
        self.module.InputDeliveryMode = SimpleNamespace(BACKGROUND="background")
        self.module.ListWindowsInput = _Input
        self.module.StartSessionInput = _Input
        self.previous = sys.modules.get("cua_driver")
        sys.modules["cua_driver"] = self.module
        self.provider = CuaDriverDesktopProvider(
            allowed_apps=(DesktopAppScope(executable=sys.executable),),
        )
        self.execution = ExecutionSessionId("cua-provider-test-execution")
        self.provider.discover_windows(1234)
        self.session_id = self.provider.open_session(
            self.execution, pid=1234, window_id=7,
            session_id="a" * 32,
        )

    def tearDown(self):
        self.provider.close()
        if self.previous is None:
            sys.modules.pop("cua_driver", None)
        else:
            sys.modules["cua_driver"] = self.previous

    def invocation(self, tool, arguments, observation=None):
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
    def guard(self, entered, revalidate=None):
        if revalidate is not None:
            revalidate()
        entered.append(True)
        yield

    def test_discovery_inspection_click_and_fresh_verification(self):
        windows = self.provider.discover_windows(1234)
        self.assertEqual(windows, [{"window_id": 7, "title": "Fixture"}])
        registry = ToolRegistry()
        self.provider.register_tools(registry)
        snapshot = registry.freeze()
        self.assertTrue(snapshot.resolve_tool("desktop_click_v1").requires_approval)
        self.assertEqual(snapshot.resolve_tool("desktop_click_v1").resource_kind.value, "desktop")
        options = _CuaDriver.options
        self.assertEqual(options.authorization.allowed_modes, ["bounded"])
        self.assertEqual(options.authorization.compatibility_mode, "bounded")
        self.assertFalse(options.authorization.unrestricted_acknowledged)
        self.assertIn("desktop:", _CuaDriver.manifest)
        self.assertIn(os.path.realpath(sys.executable), _CuaDriver.manifest)
        self.assertIn("display: false", _CuaDriver.manifest)
        self.assertIn("get_window_state", _CuaDriver.manifest)
        self.assertNotIn("type_text", _CuaDriver.manifest)
        self.assertNotIn("list_apps", _CuaDriver.manifest)

        inspect_entered = []
        inspect_revalidated = []
        initial = self.provider.execute(
            self.invocation("desktop_inspect_v1", {"session_id": self.session_id}),
            before_side_effect=lambda: self.fail("provider must revalidate through the resource guard"),
            side_effect_guard=lambda: self.guard(inspect_entered, lambda: inspect_revalidated.append(True)),
        )
        self.assertEqual(inspect_entered, [True])
        self.assertEqual(inspect_revalidated, [True])
        password = next(item for item in initial["elements"] if item["label"] == "Password")
        self.assertTrue(password["sensitive"])
        self.assertEqual(password["value"], "[REDACTED]")
        bearer = next(item for item in initial["elements"] if item["label"] == "Status")
        self.assertTrue(bearer["sensitive"])
        self.assertEqual(bearer["value"], "[REDACTED]")
        self.assertEqual(initial["revision"], 1)
        self.assertIsNone(_CuaDriver.instance.last_window_input.max_dimension)
        self.assertIsNone(_CuaDriver.instance.last_window_input.max_image_dimension)

        args = {
            "session_id": self.session_id,
            "expected_revision": initial["revision"],
            "expected_snapshot_hash": initial["snapshot_hash"],
            "target_ref": "slot-1",
        }
        entered = []
        revalidated = []
        result = self.provider.execute(
            self.invocation("desktop_click_v1", args, initial),
            before_side_effect=lambda: self.fail("guard owns the final policy revalidation"),
            side_effect_guard=lambda: self.guard(entered, lambda: revalidated.append(True)),
        )
        self.assertEqual(entered, [True])
        self.assertEqual(revalidated, [True])
        self.assertEqual(_CuaDriver.instance.clicked_tokens, ["token-increment"])
        self.assertTrue(result["verified_change"])
        self.assertEqual(result["observation"]["revision"], 2)
        count = next(item for item in result["observation"]["elements"] if item["label"] == "Count")
        self.assertEqual(count["value"], "1")

        with self.assertRaisesRegex(RuntimeError, "current desktop observation"):
            self.provider.execute(
                self.invocation("desktop_click_v1", args, initial),
                before_side_effect=lambda: self.fail("stale click reached side-effect boundary"),
                side_effect_guard=lambda: self.fail("stale click entered guard"),
            )

    def test_sensitive_targets_are_not_clickable(self):
        initial = self.provider.execute(
            self.invocation("desktop_inspect_v1", {"session_id": self.session_id}),
            before_side_effect=lambda: None,
            side_effect_guard=lambda: self.guard([]),
        )
        args = {
            "session_id": self.session_id,
            "expected_revision": initial["revision"],
            "expected_snapshot_hash": initial["snapshot_hash"],
            "target_ref": "slot-3",
        }
        with self.assertRaisesRegex(PermissionError, "sensitive"):
            self.provider.execute(
                self.invocation("desktop_click_v1", args, initial),
                before_side_effect=lambda: self.fail("sensitive click reached policy boundary"),
                side_effect_guard=lambda: self.fail("sensitive click entered side-effect guard"),
            )
        self.assertEqual(_CuaDriver.instance.clicked_tokens, [])

    def test_sessions_on_one_desktop_share_the_same_resource_lease(self):
        second = self.provider.open_session(
            ExecutionSessionId("cua-provider-second-execution"),
            pid=1234, window_id="window-8", session_id="c" * 32,
        )
        first_resource = self.provider.resource_id({"session_id": self.session_id})
        second_resource = self.provider.resource_id({"session_id": second})
        self.assertEqual(first_resource, second_resource)
        self.assertEqual(str(first_resource), "cua-desktop:local")

    def test_unselected_window_cannot_be_opened(self):
        with self.assertRaisesRegex(PermissionError, "host-side Cua Driver discovery"):
            self.provider.open_session(
                ExecutionSessionId("cua-unselected-window"),
                pid=1234, window_id=999, session_id="d" * 32,
            )

    def test_manifest_is_removed_when_provider_closes(self):
        manifest_path = self.provider._manifest_path
        self.assertTrue(manifest_path)
        self.assertTrue(os.path.isfile(manifest_path))
        self.provider.close()
        self.assertFalse(os.path.exists(manifest_path))

    def test_session_is_bound_to_execution_and_resource_identity(self):
        invocation = self.invocation("desktop_inspect_v1", {"session_id": self.session_id})
        invocation.execution_session_id = "another-execution"
        with self.assertRaises(PermissionError):
            self.provider.execute(
                invocation,
                before_side_effect=lambda: None,
                side_effect_guard=lambda: self.guard([]),
            )


if __name__ == "__main__":
    unittest.main()
