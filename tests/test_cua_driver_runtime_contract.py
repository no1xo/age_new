"""Real Cua Driver MCP stdio and bounded Linux X11/Xvfb contract test."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest

from age_new.mcp_client_runtime import MCPClientRuntime


class CuaDriverRuntimeContractTests(unittest.TestCase):
    def test_bounded_stdio_driver_observes_and_clicks_one_approved_gtk_window(self):
        from cua_driver import get_binary_path
        from mcp.client.stdio import StdioServerParameters

        binary = Path(get_binary_path()).resolve(strict=True)
        version = subprocess.run(
            [str(binary), "--version"], check=True, capture_output=True, text=True,
        ).stdout.strip()
        self.assertIn("0.79.3", version)
        subprocess.run([str(binary), "telemetry", "disable"], check=True, capture_output=True, text=True)

        for command in ("gcc", "pkg-config", "openbox"):
            self.assertIsNotNone(shutil.which(command), f"missing CI prerequisite: {command}")
        gtk_flags = subprocess.run(
            ["pkg-config", "--cflags", "--libs", "gtk+-3.0"],
            check=True, capture_output=True, text=True,
        ).stdout.split()

        with tempfile.TemporaryDirectory(prefix="age-new-cua-") as temporary:
            root = Path(temporary)
            source = root / "fixture.c"
            fixture = root / "age-new-cua-fixture"
            source.write_text(r'''#include <gtk/gtk.h>
static GtkWidget *count_label;
static int count = 0;
static void increment(GtkButton *button, gpointer data) {
    (void)button; (void)data;
    count++;
    char text[64];
    g_snprintf(text, sizeof(text), "Count: %d", count);
    gtk_label_set_text(GTK_LABEL(count_label), text);
}
int main(int argc, char **argv) {
    gtk_init(&argc, &argv);
    GtkWidget *window = gtk_window_new(GTK_WINDOW_TOPLEVEL);
    gtk_window_set_title(GTK_WINDOW(window), "Age New CUA Fixture");
    gtk_window_set_default_size(GTK_WINDOW(window), 420, 180);
    GtkWidget *box = gtk_box_new(GTK_ORIENTATION_VERTICAL, 12);
    GtkWidget *button = gtk_button_new_with_label("Increment");
    count_label = gtk_label_new("Count: 0");
    g_signal_connect(button, "clicked", G_CALLBACK(increment), NULL);
    g_signal_connect(window, "destroy", G_CALLBACK(gtk_main_quit), NULL);
    gtk_container_add(GTK_CONTAINER(window), box);
    gtk_box_pack_start(GTK_BOX(box), button, TRUE, TRUE, 8);
    gtk_box_pack_start(GTK_BOX(box), count_label, TRUE, TRUE, 8);
    gtk_widget_show_all(window);
    gtk_main();
    return 0;
}
''', encoding="utf-8")
            subprocess.run(["gcc", str(source), "-o", str(fixture), *gtk_flags], check=True)

            manifest = {
                "version": 3,
                "expires_after": "1h",
                "idle_timeout": "5m",
                "allow": {"tools": [
                    "start_session", "end_session", "list_apps", "list_windows",
                    "get_window_state", "click",
                ]},
                "resources": {
                    "apps": [{"executable": str(fixture), "launch": False, "windows": "all"}],
                    "desktop": {"display": False},
                },
            }
            manifest_path = root / "cua-capabilities.json"
            manifest_path.write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")

            openbox = subprocess.Popen(
                ["openbox", "--sm-disable"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            app = subprocess.Popen([str(fixture)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            runtime = None
            try:
                time.sleep(1.0)
                environment = dict(os.environ)
                environment.update({
                    "CUA_DRIVER_PERMISSION_MODE": "bounded",
                    "CUA_DRIVER_CAPABILITY_MANIFEST_FILE": str(manifest_path),
                    "CUA_DRIVER_CAPABILITY_MANIFEST_APPROVED": "1",
                    "XDG_SESSION_TYPE": "x11",
                    "GDK_BACKEND": "x11",
                })
                server = StdioServerParameters(
                    command=str(binary), args=["mcp"], env=environment,
                )
                runtime = MCPClientRuntime(server, read_timeout_seconds=20.0, max_tools=128)
                self.assertEqual(runtime.server_info.get("version"), "0.79.3")
                names = {tool.name for tool in runtime.list_tools()}
                required_tools = {"start_session", "end_session", "list_apps", "list_windows", "get_window_state", "click"}
                self.assertTrue(required_tools.issubset(names), f"missing={sorted(required_tools - names)} available={sorted(names)}")
                self.assertNotIn("type_text", names, "bounded capability manifest must hide unlisted input tools")

                started = runtime.call_tool("start_session", {"session": "age-new-ci"}, timeout_seconds=10)
                self.assertFalse(started.is_error)
                apps = runtime.call_tool("list_apps", {}, timeout_seconds=10)
                self.assertFalse(apps.is_error)
                app_payload = apps.structured_content
                self.assertIsInstance(app_payload, dict)
                matching = [item for item in app_payload.get("apps", []) if item.get("pid") == app.pid]
                self.assertEqual(len(matching), 1)

                windows = runtime.call_tool(
                    "list_windows", {"pid": app.pid, "on_screen_only": True}, timeout_seconds=10,
                )
                self.assertFalse(windows.is_error)
                window_payload = windows.structured_content
                self.assertIsInstance(window_payload, dict)
                matching_windows = [
                    item for item in window_payload.get("windows", [])
                    if item.get("pid") == app.pid and item.get("title") == "Age New CUA Fixture"
                ]
                self.assertEqual(len(matching_windows), 1)
                window_id = matching_windows[0]["window_id"]

                def observe():
                    result = runtime.call_tool("get_window_state", {
                        "pid": app.pid,
                        "window_id": window_id,
                        "session": "age-new-ci",
                        "include_accessibility_tree": True,
                        "include_screenshot": False,
                        "tree_format": "elements",
                        "max_elements": 40,
                        "max_depth": 8,
                        "timeout_ms": 5000,
                    }, timeout_seconds=10)
                    self.assertFalse(result.is_error)
                    payload = result.structured_content
                    self.assertIsInstance(payload, dict)
                    self.assertFalse(payload.get("degraded", False))
                    self.assertFalse(payload.get("truncated", False))
                    self.assertTrue(payload.get("elements_complete", True))
                    return payload

                before = observe()
                buttons = [item for item in before.get("elements", []) if item.get("label") == "Increment"]
                self.assertEqual(len(buttons), 1)
                token = buttons[0].get("element_token")
                self.assertIsInstance(token, str)
                self.assertTrue(token.startswith(str(before["snapshot_id"]) + ":"))
                click = runtime.call_tool("click", {
                    "target": {"kind": "window", "pid": app.pid, "window_id": window_id},
                    "element_token": token,
                    "delivery_mode": "background",
                    "button": "left",
                    "count": 1,
                    "session": "age-new-ci",
                }, timeout_seconds=10)
                self.assertFalse(click.is_error)
                after = observe()
                self.assertNotEqual(before.get("snapshot_id"), after.get("snapshot_id"))
                self.assertTrue(any(item.get("label") == "Count: 1" for item in after.get("elements", [])))

                ended = runtime.call_tool("end_session", {"session": "age-new-ci"}, timeout_seconds=10)
                self.assertFalse(ended.is_error)
            finally:
                if runtime is not None:
                    runtime.close()
                app.terminate()
                try:
                    app.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    app.kill()
                    app.wait(timeout=5)
                openbox.terminate()
                try:
                    openbox.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    openbox.kill()
                    openbox.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
