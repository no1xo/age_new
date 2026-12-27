"""Cua Driver adapter contract tests using a deterministic typed SDK double."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import ModuleType, SimpleNamespace
import sys
import unittest

from age_new.domain.ids import ExecutionSessionId
from age_new.cua_driver_desktop_provider import CuaDriverDesktopProvider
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
        return SimpleNamespace(windows=[SimpleNamespace(window_id="window-7", title="Fixture")])

    async def get_window_state(self, value):
        self.last_window_input = value
        elements = [
            SimpleNamespace(element_token="token-increment", label="Increment", role="button", value=""),
            SimpleNamespace(element_token="token-count", label="Count", role="text", value=str(self.count)),
            SimpleNamespace(element_token="token-password", label="Password", role="text", value="secret-value"),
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

    @classmethod
    def create(cls, *, embedded):
        assert embedded is True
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
        self.module.EndSessionInput = _Input
        self.module.GetWindowStateInput = _Input
        self.module.InputDeliveryMode = SimpleNamespace(BACKGROUND="background")
        self.module.ListWindowsInput = _Input
        self.module.StartSessionInput = _Input
        self.previous = sys.modules.get("cua_driver")
        sys.modules["cua_driver"] = self.module
        self.provider = CuaDriverDesktopProvider()
        self.execution = ExecutionSessionId("cua-provider-test-execution")
        self.session_id = self.provider.open_session(
            self.execution, pid=1234, window_id="window-7",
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
    def guard(self, entered):
        entered.append(True)
        yield

    def test_discovery_inspection_click_and_fresh_verification(self):
        windows = self.provider.discover_windows(1234)
        self.assertEqual(windows, [{"window_id": "window-7", "title": "Fixture"}])
        registry = ToolRegistry()
        self.provider.register_tools(registry)
        snapshot = registry.freeze()
        self.assertTrue(snapshot.resolve_tool("desktop_click_v1").requires_approval)
        self.assertEqual(snapshot.resolve_tool("desktop_click_v1").resource_kind.value, "desktop")

        initial = self.provider.execute(
            self.invocation("desktop_inspect_v1", {"session_id": self.session_id}),
            before_side_effect=lambda: None,
            side_effect_guard=lambda: self.guard([]),
        )
        password = next(item for item in initial["elements"] if item["label"] == "Password")
        self.assertTrue(password["sensitive"])
        self.assertEqual(password["value"], "[REDACTED]")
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
        result = self.provider.execute(
            self.invocation("desktop_click_v1", args, initial),
            before_side_effect=lambda: None,
            side_effect_guard=lambda: self.guard(entered),
        )
        self.assertEqual(entered, [True])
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
