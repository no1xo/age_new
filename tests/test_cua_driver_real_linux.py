"""Real bounded Cua Driver MCP E2E on Linux/X11 with an allowlist escape test."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from importlib.util import find_spec
import json
import os
import platform
import re
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace

from age_new.domain.ids import ExecutionSessionId
from age_new.cua_driver_desktop_provider import CuaDriverDesktopProvider, CuaDesktopProviderError
from age_new.tool_executor import ToolExecutionNotDispatched, ToolExecutionOutcomeUnknown


_GTK_FIXTURE = r'''
import gi
import json
import os
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk
window = Gtk.Window(title="Age New CUA Fixture")
window.set_wmclass("AgeNewCuaFixture", "AgeNewCuaFixture")
window.set_default_size(360, 180)
box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
label = Gtk.Label(label="Count: 0")
label.get_accessible().set_name("Count")
input_entry = Gtk.Entry()
input_entry.set_placeholder_text("Search")
input_entry.get_accessible().set_name("Search")
state = {"count": 0, "input": "", "submitted": False}
state_path = os.environ["AGE_NEW_CUA_FIXTURE_STATE"]
def publish_state():
    with open(state_path, "w", encoding="utf-8") as stream:
        json.dump(state, stream)
def increment(_button):
    state["count"] += 1
    label.set_text("Count: " + str(state["count"]))
    publish_state()
def input_changed(entry):
    state["input"] = entry.get_text()
    publish_state()
def input_activated(_entry):
    state["submitted"] = True
    publish_state()
input_entry.connect("changed", input_changed)
input_entry.connect("activate", input_activated)
button = Gtk.Button(label="Increment")
button.connect("clicked", increment)
box.pack_start(label, True, True, 0)
box.pack_start(input_entry, True, True, 0)
box.pack_start(button, True, True, 0)
window.add(box)
window.connect("destroy", Gtk.main_quit)
window.show_all()
input_entry.grab_focus()
publish_state()
Gtk.main()
'''


@unittest.skipUnless(
    platform.system() == "Linux"
    and find_spec("mcp") is not None
    and bool(os.environ.get("AGE_NEW_CUA_DRIVER_BINARY"))
    and os.path.isfile(os.environ.get("AGE_NEW_CUA_DRIVER_BINARY", ""))
    and bool(os.environ.get("AGE_NEW_CUA_DRIVER_BINARY_SHA256"))
    and bool(os.environ.get("DISPLAY"))
    and os.environ.get("AGE_NEW_CUA_REAL_E2E") == "1",
    "requires the pinned Cua Driver binary, MCP SDK and an X11/AT-SPI desktop",
)
class CuaDriverBoundedMcpLinuxTests(unittest.TestCase):
    def test_bounded_mcp_inspects_and_clicks_only_the_approved_window(self):
        with tempfile.TemporaryDirectory(prefix="age-new-cua-test-") as temp_root:
            state_path = str(Path(temp_root) / "gtk-state.json")
            with patch.dict(os.environ, {"AGE_NEW_CUA_FIXTURE_STATE": state_path}):
                self._run_bounded_fixture(state_path)

    def _run_bounded_fixture(self, state_path):
        app = subprocess.Popen(
            ["/usr/bin/python3", "-c", _GTK_FIXTURE],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env={**os.environ, "GTK_A11Y": "1", "AGE_NEW_CUA_FIXTURE_STATE": state_path},
        )
        other = None
        provider = CuaDriverDesktopProvider(
            allowed_executables=("/usr/bin/python3",),
            binary_path=os.environ["AGE_NEW_CUA_DRIVER_BINARY"],
            expected_binary_sha256=os.environ["AGE_NEW_CUA_DRIVER_BINARY_SHA256"],
            action_timeout_seconds=20,
        )
        execution = ExecutionSessionId("cua-real-linux-e2e")
        session_id = "b" * 32
        try:
            windows = []
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline and app.poll() is None:
                try:
                    windows = provider.discover_windows(app.pid)
                except Exception:
                    windows = []
                if any(item["title"] == "Age New CUA Fixture" for item in windows):
                    break
                time.sleep(0.25)
            window = next(
                (item for item in windows if item["title"] == "Age New CUA Fixture"),
                None,
            )
            if window is None:
                try:
                    raw_windows = provider._call(
                        "list_windows", {"pid": app.pid, "on_screen_only": True},
                    )
                except Exception as error:
                    raw_windows = {"error": type(error).__name__ + ": " + str(error)}
                try:
                    process_executable = os.readlink(f"/proc/{app.pid}/exe")
                except OSError as error:
                    process_executable = type(error).__name__ + ": " + str(error)
                try:
                    process_identity = provider._resolve_process_identity(app.pid)
                except Exception as error:
                    process_identity = type(error).__name__ + ": " + str(error)
                self.fail(
                    "bounded CUA Driver did not discover the allowed GTK window; "
                    f"pid={app.pid}, returncode={app.poll()}, exe={process_executable}, "
                    f"allowlist={provider.allowed_executables}, identity={process_identity}, "
                    f"windows={raw_windows}"
                )
            provider.open_session(
                execution, pid=app.pid, window_id=window["window_id"], session_id=session_id,
            )
            args = {"session_id": session_id}
            before = provider.execute(
                _invocation(provider, execution, "desktop_inspect_v1", args),
                before_side_effect=lambda: None,
                side_effect_guard=lambda: _guard(),
            )
            button = next(
                (item for item in before["elements"] if item["label"] == "Increment"),
                None,
            )
            self.assertIsNotNone(button, f"Increment button missing: {before['elements']}")
            click_args = {
                "session_id": session_id,
                "expected_revision": before["revision"],
                "expected_snapshot_hash": before["snapshot_hash"],
                "target_ref": button["target_ref"],
            }
            try:
                result = provider.execute(
                    _invocation(provider, execution, "desktop_click_v1", click_args, before),
                    before_side_effect=lambda: None,
                    side_effect_guard=lambda: _guard(),
                )
            except (CuaDesktopProviderError, ToolExecutionNotDispatched, ToolExecutionOutcomeUnknown) as error:
                # An unconfirmed background route is an unknown operation,
                # never a successful click. Xvfb may not provide uinput.
                self.assertIn(getattr(error, "dispatch_outcome", "unknown"), {"not_dispatched", "unknown"})
                self.assertIn(json.loads(Path(state_path).read_text(encoding="utf-8"))["count"], {0, 1})
            else:
                self.assertEqual(result["action"], "click")
                self.assertEqual(result["status"], "verified")
                self.assertTrue(result["verified_change"], result)
                self.assertEqual(json.loads(Path(state_path).read_text(encoding="utf-8"))["count"], 1)

            latest = provider.execute(
                _invocation(provider, execution, "desktop_inspect_v1", {"session_id": session_id}),
                before_side_effect=lambda: None,
                side_effect_guard=_guard,
            )
            editable = [
                item for item in latest["elements"]
                if item["editable"] and item["target_ref"] is not None and item["label"] == "Search"
            ]
            self.assertTrue(editable, latest["elements"])
            typed_value = "cua-virtual-input-42"
            set_arguments = {
                "session_id": session_id,
                "expected_revision": latest["revision"],
                "expected_snapshot_hash": latest["snapshot_hash"],
                "target_ref": editable[0]["target_ref"],
                "value": typed_value,
            }
            set_result = provider.execute(
                _invocation(provider, execution, "desktop_set_value_v1", set_arguments, latest),
                before_side_effect=lambda: None,
                side_effect_guard=_guard,
            )
            self.assertTrue(set_result["verified_value"], set_result)
            self.assertNotIn(typed_value, json.dumps(set_result))
            self.assertEqual(
                json.loads(Path(state_path).read_text(encoding="utf-8"))["input"],
                typed_value,
            )
            redacted = next(
                item for item in set_result["observation"]["elements"]
                if item["target_ref"] == editable[0]["target_ref"]
            )
            self.assertEqual(redacted["value"], "[REDACTED]")

            key_arguments = {
                "session_id": session_id,
                "expected_revision": set_result["observation"]["revision"],
                "expected_snapshot_hash": set_result["observation"]["snapshot_hash"],
                "target_ref": redacted["target_ref"],
                "key": "enter",
                "modifiers": [],
            }
            original_call = provider._call
            press_calls = []
            def tracked_call(name, arguments, **kwargs):
                if name == "press_key":
                    press_calls.append(dict(arguments))
                return original_call(name, arguments, **kwargs)
            provider._call = tracked_call
            try:
                key_result = provider.execute(
                    _invocation(
                        provider, execution, "desktop_press_key_v1",
                        key_arguments, set_result["observation"],
                    ),
                    before_side_effect=lambda: None,
                    side_effect_guard=_guard,
                )
            except (CuaDesktopProviderError, ToolExecutionNotDispatched, ToolExecutionOutcomeUnknown) as error:
                # Unknown outcomes may already have crossed the dispatch
                # boundary. Never retry; only accept the structured outcome.
                self.assertIn(getattr(error, "dispatch_outcome", "unknown"), {"not_dispatched", "unknown"})
            else:
                self.assertEqual(key_result["status"], "dispatched", key_result)
                self.assertEqual(key_result["driver_effect"], "confirmed", key_result)
                # The driver confirms X-server event delivery, not completion
                # of the GTK application's event handler. Allow the event loop
                # a bounded settling window, then require the application-level
                # activation evidence before treating this E2E as successful.
                state = _wait_for_fixture_submission(state_path, timeout_seconds=2.0)
                self.assertTrue(
                    state.get("submitted") is True,
                    "CUA confirmed Enter dispatch but GTK did not observe activation "
                    f"within the bounded wait; driver_result={key_result}; "
                    f"submitted={state.get('submitted')!r}",
                )
            self.assertEqual(len(press_calls), 1)

            other = subprocess.Popen(
                ["/usr/bin/xmessage", "-title", "Unapproved CUA Target", "must remain out of scope"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=os.environ.copy(),
            )
            unapproved_window_id = None
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and other.poll() is None:
                tree = subprocess.run(
                    ["xwininfo", "-root", "-tree"],
                    capture_output=True, text=True, timeout=5, check=False,
                )
                match = re.search(r'(0x[0-9a-fA-F]+)\s+"Unapproved CUA Target"', tree.stdout)
                if match:
                    unapproved_window_id = int(match.group(1), 16)
                    break
                time.sleep(0.2)
            self.assertIsNotNone(
                unapproved_window_id,
                f"xmessage fixture window missing; pid={other.pid}, returncode={other.poll()}",
            )
            denied = provider._runtime.call_tool(
                "get_window_state",
                {
                    "pid": other.pid,
                    "window_id": unapproved_window_id,
                    "include_accessibility_tree": True,
                    "include_screenshot": False,
                },
                timeout_seconds=5,
            )
            self.assertTrue(denied.is_error, "CUA bounded manifest allowed an unapproved executable")
        finally:
            provider.close()
            for process in (app, other):
                if process is not None:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)


def _invocation(provider, execution, tool, arguments, observation=None):
    return SimpleNamespace(
        tool_name=tool,
        arguments=arguments,
        execution_session_id=str(execution),
        resource_id=str(provider.resource_id(arguments)),
        deadline_at=datetime.now(timezone.utc) + timedelta(seconds=20),
        is_cancelled=lambda: False,
        observation_id=observation["observation_id"] if observation else None,
        observation_version=observation["revision"] if observation else None,
        observed_at=datetime.fromisoformat(observation["observed_at"]) if observation else None,
    )


def _wait_for_fixture_submission(state_path, *, timeout_seconds):
    deadline = time.monotonic() + timeout_seconds
    last_state = {}
    while True:
        try:
            last_state = json.loads(Path(state_path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            last_state = {}
        if last_state.get("submitted") is True or time.monotonic() >= deadline:
            return last_state
        time.sleep(0.02)


@contextmanager
def _guard():
    yield


if __name__ == "__main__":
    unittest.main()
