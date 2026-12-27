"""Real Linux Cua Driver SDK smoke test under X11/AT-SPI (GitHub-hosted Xvfb)."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from importlib.util import find_spec
import os
import platform
import subprocess
import time
import unittest
from types import SimpleNamespace

from age_new.domain.ids import ExecutionSessionId
from age_new.cua_driver_desktop_provider import CuaDriverDesktopProvider, DesktopAppScope


_GTK_FIXTURE = r'''
import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk

window = Gtk.Window(title="Age New CUA Fixture")
window.set_default_size(360, 160)
box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
label = Gtk.Label(label="Count: 0")
button = Gtk.Button(label="Increment")
state = {"count": 0}
def increment(_button):
    state["count"] += 1
    label.set_text("Count: " + str(state["count"]))
button.connect("clicked", increment)
box.pack_start(label, True, True, 0)
box.pack_start(button, True, True, 0)
window.add(box)
window.connect("destroy", Gtk.main_quit)
window.show_all()
Gtk.main()
'''


@unittest.skipUnless(
    platform.system() == "Linux"
    and find_spec("cua_driver") is not None
    and bool(os.environ.get("DISPLAY"))
    and os.environ.get("AGE_NEW_CUA_REAL_E2E") == "1",
    "requires the optional Cua Driver SDK and an X11/AT-SPI desktop",
)
class CuaDriverLinuxE2ETests(unittest.TestCase):
    def test_real_driver_observes_and_clicks_a_native_gtk_window(self):
        app = subprocess.Popen(
            ["/usr/bin/python3", "-c", _GTK_FIXTURE],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env={**os.environ, "GTK_A11Y": "1"},
        )
        provider = CuaDriverDesktopProvider(
            allowed_apps=(DesktopAppScope(executable=os.path.realpath("/usr/bin/python3")),),
            action_timeout_seconds=12,
        )
        session_id = "b" * 32
        execution = ExecutionSessionId("cua-real-linux-e2e")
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
            self.assertIsNotNone(window, "Cua Driver did not discover the GTK fixture window")
            provider.open_session(
                execution, pid=app.pid, window_id=window["window_id"], session_id=session_id,
            )
            denied = provider._runtime.run(
                provider._runtime.driver.call_tool("list_apps", "{}"),
                timeout=5,
            )
            self.assertTrue(denied.is_error, denied.raw_json)
            arguments = {"session_id": session_id}
            inspect = SimpleNamespace(
                tool_name="desktop_inspect_v1", arguments=arguments,
                execution_session_id=str(execution),
                resource_id=str(provider.resource_id(arguments)),
                deadline_at=datetime.now(timezone.utc) + timedelta(seconds=15),
                is_cancelled=lambda: False,
                observation_id=None, observation_version=None, observed_at=None,
            )
            before = provider.execute(
                inspect, before_side_effect=lambda: None,
                side_effect_guard=lambda: _guard(),
            )
            button = next(
                (item for item in before["elements"] if item["label"] == "Increment"),
                None,
            )
            self.assertIsNotNone(button, f"Increment button missing from CUA accessibility tree: {before['elements']}")
            click_args = {
                "session_id": session_id,
                "expected_revision": before["revision"],
                "expected_snapshot_hash": before["snapshot_hash"],
                "target_ref": button["target_ref"],
            }
            click = SimpleNamespace(
                tool_name="desktop_click_v1", arguments=click_args,
                execution_session_id=str(execution),
                resource_id=str(provider.resource_id(click_args)),
                deadline_at=datetime.now(timezone.utc) + timedelta(seconds=15),
                is_cancelled=lambda: False,
                observation_id=before["observation_id"],
                observation_version=before["revision"],
                observed_at=datetime.fromisoformat(before["observed_at"]),
            )
            result = provider.execute(
                click, before_side_effect=lambda: None,
                side_effect_guard=lambda: _guard(),
            )
            self.assertTrue(result["verified_change"], result)
            self.assertTrue(
                any("Count: 1" in item["label"] or item["value"] == "1"
                    for item in result["observation"]["elements"]),
                result["observation"]["elements"],
            )
        finally:
            provider.close()
            app.terminate()
            try:
                app.wait(timeout=5)
            except subprocess.TimeoutExpired:
                app.kill()
                app.wait(timeout=5)


@contextmanager
def _guard():
    yield


if __name__ == "__main__":
    unittest.main()
