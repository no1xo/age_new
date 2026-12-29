"""Focused Playwright adapter tests against a deterministic loopback fixture."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.util import find_spec
import time
from threading import Event, Thread
from types import SimpleNamespace
import unittest

from age_new.domain.ids import ExecutionSessionId, TabId
from age_new.playwright_browser_provider import (
    BrowserObservationMismatch,
    PlaywrightBrowserProvider,
)
from age_new.tool_registry import ToolRegistry


class _FixtureHandler(BaseHTTPRequestHandler):
    slow_navigation_started = Event()

    def do_GET(self):
        if self.path == "/slow-navigation":
            self.slow_navigation_started.set()
            time.sleep(0.5)
            body = b"<!doctype html><title>slow navigation fixture</title>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/download":
            body = b"age-new-playwright-download-fixture"
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", 'attachment; filename="../fixture report.bin"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        body = b"""<!doctype html><html><head><title>Age New Fixture</title></head>
        <body><form id="query-form" onsubmit="event.preventDefault(); document.getElementById('status').textContent='submitted';">
        <label for="query">Query</label><input id="query" aria-label="Query">
        <button type="submit">Submit query</button></form>
        <input type="password" aria-label="Password" value="fixture-secret">
        <button type="button">Continue</button>
        <button type="button" onclick="document.getElementById('status').textContent='unknown-clicked';">Unknown</button>
        <a href="/download">Download report</a>
        <p id="status">ready</p></body></html>"""
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


@unittest.skipUnless(find_spec("playwright"), "install the optional browser extra")
class PlaywrightBrowserProviderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _FixtureHandler)
        cls.server_thread = Thread(target=cls.server.serve_forever, daemon=True)
        cls.server_thread.start()
        cls.url = f"http://127.0.0.1:{cls.server.server_address[1]}/"
        cls.origin = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.server_thread.join(timeout=2)

    def setUp(self):
        self.provider = PlaywrightBrowserProvider(
            allowed_origins=(self.origin,),
            headless=True,
        )

    def tearDown(self):
        self.provider.close()

    def _invocation(self, session_id, execution_session_id, *, tool_name, arguments, **context):
        return SimpleNamespace(
            tool_name=tool_name,
            arguments=arguments,
            resource_id=str(self.provider.resource_id(arguments)),
            execution_session_id=str(execution_session_id),
            deadline_at=datetime.now(timezone.utc) + timedelta(seconds=15),
            is_cancelled=lambda: False,
            tab_id=context.get("tab_id"),
            origin=context.get("origin"),
            observation_id=context.get("observation_id"),
            observation_version=context.get("observation_version"),
            observed_at=context.get("observed_at"),
        )

    @contextmanager
    def _guard(self, before_side_effect, entered):
        before_side_effect()
        entered.append(True)
        yield

    def test_navigation_and_inspection_are_bounded_and_observation_bound(self):
        tab_id = TabId("playwright-test-tab")
        execution_session_id = ExecutionSessionId("playwright-test-execution")
        session_id = self.provider.open_session(tab_id, execution_session_id)
        entered = []
        initial = self._invocation(
            session_id, execution_session_id,
            tool_name="browser_navigate_v1",
            arguments={"session_id": str(session_id), "url": self.url + "?token=fixture-secret"},
        )
        result = self.provider.execute(
            initial,
            before_side_effect=lambda: None,
            side_effect_guard=lambda: self._guard(lambda: None, entered),
        )
        self.assertEqual(result["origin"], self.origin)
        self.assertNotIn("token", result["page_url"])
        self.assertNotIn("fixture-secret", str(result))
        self.assertEqual(result["revision"], 1)
        self.assertTrue(any(slot["label"] == "Continue" for slot in result["slots"]))
        password = next(slot for slot in result["slots"] if slot["label"] == "Password")
        self.assertTrue(password["sensitive"])
        self.assertEqual(password["text"], "[REDACTED]")
        self.assertNotIn("fixture-secret", str(result))
        self.assertTrue(entered)

        observed_at = datetime.fromisoformat(result["observed_at"])
        inspect = self._invocation(
            session_id, execution_session_id,
            tool_name="browser_inspect_v1",
            arguments={
                "session_id": str(session_id),
                "expected_revision": result["revision"],
                "expected_snapshot_hash": result["snapshot_hash"],
            },
            tab_id=str(tab_id),
            origin=result["origin"],
            observation_id=result["observation_id"],
            observation_version=result["revision"],
            observed_at=observed_at,
        )
        next_result = self.provider.execute(
            inspect,
            before_side_effect=lambda: None,
            side_effect_guard=lambda: self._guard(lambda: None, entered),
        )
        self.assertEqual(next_result["revision"], 2)
        self.assertEqual(next_result["sequence"], 2)

    def test_closed_page_invalidates_session_without_automatic_replay(self):
        tab = TabId("playwright-crash-tab")
        execution = ExecutionSessionId("playwright-crash-execution")
        session_id = self.provider.open_session(tab, execution)
        self.provider.execute(
            self._invocation(session_id, execution, tool_name="browser_navigate_v1",
                arguments={"session_id": str(session_id), "url": self.url}),
            before_side_effect=lambda: None,
            side_effect_guard=lambda: self._guard(lambda: None, []),
        )
        session = self.provider._sessions[str(session_id)]
        session.page.close()
        self.assertEqual(session.unavailable_reason, "page_closed")
        self.assertTrue(session.state._closed)
        retry = self._observed_invocation(
            session_id, execution, tool_name="browser_click_v1", arguments={"target_ref": "slot-4"},
        )
        with self.assertRaisesRegex(RuntimeError, "instead of replaying"):
            self.provider.execute(
                retry,
                before_side_effect=lambda: self.fail("unavailable session must fail before side effect"),
                side_effect_guard=lambda: self.fail("unavailable session must not enter policy side-effect guard"),
            )
        self.assertEqual(session.unavailable_reason, "page_closed")

    @unittest.skipUnless(find_spec("psutil"), "install the optional browser extra with process inspection")
    def test_os_killed_chromium_process_invalidates_sessions_and_requires_new_session(self):
        import psutil

        tab = TabId("playwright-os-kill-tab")
        execution = ExecutionSessionId("playwright-os-kill-execution")
        session_id = self.provider.open_session(tab, execution)
        self.provider.execute(
            self._invocation(
                session_id, execution, tool_name="browser_navigate_v1",
                arguments={"session_id": str(session_id), "url": self.url},
            ),
            before_side_effect=lambda: None,
            side_effect_guard=lambda: self._guard(lambda: None, []),
        )
        session = self.provider._sessions[str(session_id)]
        browser = self.provider._browser
        browser_processes = []
        for process in psutil.process_iter(["name", "cmdline"]):
            try:
                executable_name = (process.info.get("name") or "").lower()
                argv = process.info.get("cmdline") or []
                if "chrome" not in executable_name and "chromium" not in executable_name:
                    continue
                if any(arg.startswith("--type=") for arg in argv):
                    continue
                if "--remote-debugging-pipe" not in argv:
                    continue
                if not any(arg.startswith("--user-data-dir=") for arg in argv):
                    continue
                browser_processes.append(process)
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue

        self.assertEqual(
            len(browser_processes), 1,
            "must identify exactly the provider's top-level Chromium browser process",
        )
        browser_process = browser_processes[0]
        try:
            descendants = browser_process.children(recursive=True)
        except psutil.NoSuchProcess:
            descendants = []
        targets = [browser_process, *descendants]
        for process in targets:
            try:
                process.kill()
            except psutil.NoSuchProcess:
                pass
        _, alive = psutil.wait_procs(targets, timeout=10)
        self.assertFalse(alive, "Chromium process tree must terminate")
        deadline = time.monotonic() + 10
        while browser.is_connected() and time.monotonic() < deadline:
            try:
                # Drive the sync Playwright dispatcher so the real browser-close
                # notification is consumed after the OS process exits.
                session.page.wait_for_timeout(50)
            except Exception:
                pass
            time.sleep(0.05)
        self.assertFalse(browser.is_connected(), "Chromium process termination must disconnect Playwright")
        self.assertIn(session.unavailable_reason, {"page_closed", "browser_disconnected"})
        self.assertTrue(session.state._closed)

        retry = self._observed_invocation(
            session_id, execution, tool_name="browser_click_v1",
            arguments={"target_ref": "slot-4"},
        )
        with self.assertRaisesRegex(RuntimeError, "instead of replaying"):
            self.provider.execute(
                retry,
                before_side_effect=lambda: self.fail("dead browser session must fail before side effect"),
                side_effect_guard=lambda: self.fail("dead browser session must not enter side-effect guard"),
            )

        fresh_execution = ExecutionSessionId("playwright-os-kill-fresh-execution")
        fresh_session_id = self.provider.open_session(
            TabId("playwright-os-kill-fresh-tab"), fresh_execution,
        )
        self.assertNotEqual(fresh_session_id, session_id)
        fresh_session = self.provider._sessions[str(fresh_session_id)]
        self.assertIsNone(fresh_session.unavailable_reason)
        observed = self.provider.execute(
            self._invocation(
                fresh_session_id, fresh_execution, tool_name="browser_navigate_v1",
                arguments={"session_id": str(fresh_session_id), "url": self.url},
            ),
            before_side_effect=lambda: None,
            side_effect_guard=lambda: self._guard(lambda: None, []),
        )
        self.assertEqual(observed["origin"], self.origin)
        self.assertIsNone(fresh_session.unavailable_reason)

    def test_inspection_rejects_mismatched_trusted_task_observation(self):
        tab_id = TabId("playwright-mismatch-tab")
        execution_session_id = ExecutionSessionId("playwright-mismatch-execution")
        session_id = self.provider.open_session(tab_id, execution_session_id)
        self.provider.execute(
            self._invocation(
                session_id, execution_session_id,
                tool_name="browser_navigate_v1",
                arguments={"session_id": str(session_id), "url": self.url},
            ),
            before_side_effect=lambda: None,
            side_effect_guard=lambda: self._guard(lambda: None, []),
        )
        current = self.provider._sessions[str(session_id)].state.current_observation
        invocation = self._invocation(
            session_id, execution_session_id,
            tool_name="browser_inspect_v1",
            arguments={
                "session_id": str(session_id),
                "expected_revision": current.revision,
                "expected_snapshot_hash": current.snapshot_hash,
            },
            tab_id=str(tab_id),
            origin=current.origin.value,
            observation_id="wrong-session:1",
            observation_version=current.revision,
            observed_at=current.observed_at,
        )
        with self.assertRaises(BrowserObservationMismatch):
            self.provider.execute(
                invocation,
                before_side_effect=lambda: None,
                side_effect_guard=lambda: self._guard(lambda: None, []),
            )

    def test_contexts_are_isolated_and_navigation_is_allowlisted(self):
        first = self.provider.open_session(
            TabId("playwright-isolated-tab-1"),
            ExecutionSessionId("playwright-isolated-exec-1"),
        )
        second = self.provider.open_session(
            TabId("playwright-isolated-tab-2"),
            ExecutionSessionId("playwright-isolated-exec-2"),
        )
        self.provider.execute(
            self._invocation(
                first, ExecutionSessionId("playwright-isolated-exec-1"),
                tool_name="browser_navigate_v1",
                arguments={"session_id": str(first), "url": self.url},
            ),
            before_side_effect=lambda: None,
            side_effect_guard=lambda: self._guard(lambda: None, []),
        )
        self.assertNotEqual(
            self.provider._sessions[str(first)].page.url,
            self.provider._sessions[str(second)].page.url,
        )
        denied = self._invocation(
            second, ExecutionSessionId("playwright-isolated-exec-2"),
            tool_name="browser_navigate_v1",
            arguments={"session_id": str(second), "url": "https://example.com/"},
        )
        with self.assertRaises(PermissionError):
            self.provider.execute(
                denied,
                before_side_effect=lambda: None,
                side_effect_guard=lambda: self._guard(lambda: None, []),
            )

    def _observed_invocation(self, session_id, execution, *, tool_name, arguments):
        session = self.provider._sessions[str(session_id)]
        current = session.state.current_observation
        return self._invocation(session_id, execution, tool_name=tool_name,
            arguments={"session_id": str(session_id), "expected_revision": current.revision,
                "expected_snapshot_hash": current.snapshot_hash, **arguments},
            tab_id=str(session.tab_id), origin=current.origin.value,
            observation_id=f"{session_id}:{current.sequence}", observation_version=current.revision,
            observed_at=current.observed_at)

    def test_fill_click_and_submit_are_observation_bound_and_guarded(self):
        tab = TabId("playwright-actions-tab")
        execution = ExecutionSessionId("playwright-actions-execution")
        session_id = self.provider.open_session(tab, execution)
        entered = []
        observed = self.provider.execute(self._invocation(session_id, execution,
            tool_name="browser_navigate_v1", arguments={"session_id": str(session_id), "url": self.url}),
            before_side_effect=lambda: None, side_effect_guard=lambda: self._guard(lambda: None, entered))
        filled = self.provider.execute(self._observed_invocation(session_id, execution, tool_name="browser_fill_v1",
            arguments={"target_ref": "slot-1", "value": "query"}), before_side_effect=lambda: None,
            side_effect_guard=lambda: self._guard(lambda: None, entered))
        self.assertEqual(filled["action"], "fill")
        self.assertGreater(filled["resulting_sequence"], observed["sequence"])
        clicked = self.provider.execute(self._observed_invocation(session_id, execution, tool_name="browser_click_v1",
            arguments={"target_ref": "slot-4"}), before_side_effect=lambda: None,
            side_effect_guard=lambda: self._guard(lambda: None, entered))
        self.assertEqual(clicked["action"], "click")
        submitted = self.provider.execute(self._observed_invocation(session_id, execution, tool_name="browser_submit_v1",
            arguments={"target_ref": "slot-2"}), before_side_effect=lambda: None,
            side_effect_guard=lambda: self._guard(lambda: None, entered))
        self.assertEqual(submitted["action"], "submit")
        self.assertEqual(self.provider._sessions[str(session_id)].page.locator("#status").inner_text(), "submitted")
        self.assertGreater(submitted["resulting_sequence"], clicked["resulting_sequence"])
        self.assertTrue(submitted["evidence_ref"].startswith("browser-observation:"))
        self.assertGreaterEqual(len(entered), 6)

    def test_actions_reject_stale_snapshots_and_sensitive_targets(self):
        tab = TabId("playwright-stale-actions-tab")
        execution = ExecutionSessionId("playwright-stale-actions-execution")
        session_id = self.provider.open_session(tab, execution)
        observed = self.provider.execute(self._invocation(session_id, execution,
            tool_name="browser_navigate_v1", arguments={"session_id": str(session_id), "url": self.url}),
            before_side_effect=lambda: None, side_effect_guard=lambda: self._guard(lambda: None, []))
        stale = self._observed_invocation(session_id, execution, tool_name="browser_fill_v1",
            arguments={"target_ref": "slot-1", "value": "blocked"})
        self.provider.execute(self._invocation(session_id, execution, tool_name="browser_inspect_v1",
            arguments={"session_id": str(session_id), "expected_revision": observed["revision"],
                "expected_snapshot_hash": observed["snapshot_hash"]}, tab_id=str(tab), origin=observed["origin"],
            observation_id=observed["observation_id"], observation_version=observed["revision"],
            observed_at=datetime.fromisoformat(observed["observed_at"])), before_side_effect=lambda: None,
            side_effect_guard=lambda: self._guard(lambda: None, []))
        with self.assertRaises(BrowserObservationMismatch):
            self.provider.execute(stale, before_side_effect=lambda: None,
                side_effect_guard=lambda: self._guard(lambda: None, []))
        current = self.provider._sessions[str(session_id)].state.current_observation
        sensitive = self._invocation(session_id, execution, tool_name="browser_fill_v1",
            arguments={"session_id": str(session_id), "expected_revision": current.revision,
                "expected_snapshot_hash": current.snapshot_hash, "target_ref": "slot-3", "value": "secret"},
            tab_id=str(tab), origin=current.origin.value, observation_id=f"{session_id}:{current.sequence}",
            observation_version=current.revision, observed_at=current.observed_at)
        with self.assertRaises(PermissionError):
            self.provider.execute(sensitive, before_side_effect=lambda: None,
                side_effect_guard=lambda: self._guard(lambda: None, []))

    def test_registers_closed_policy_bound_browser_tools(self):
        registry = ToolRegistry()
        self.provider.register_tools(registry)
        snapshot = registry.freeze()
        self.assertEqual(
            {item.definition.name for item in snapshot.registrations},
            {"browser_navigate_v1", "browser_inspect_v1", "browser_screenshot_v1", "browser_download_v1", "browser_click_v1", "browser_fill_v1", "browser_submit_v1"},
        )
        self.assertTrue(all(item.resource_scope_required for item in snapshot.registrations))
        self.assertTrue(snapshot.resolve_tool("browser_submit_v1").requires_approval)
        self.assertTrue(snapshot.resolve_tool("browser_screenshot_v1").requires_approval)
        self.assertTrue(snapshot.resolve_tool("browser_download_v1").requires_approval)
        self.assertFalse(snapshot.resolve_tool("browser_click_v1").requires_approval)
        self.assertFalse(snapshot.resolve_tool("browser_fill_v1").requires_approval)


    def test_provider_restart_uses_new_resource_identity_and_rejects_stale_observation(self):
        tab = TabId("playwright-restart-tab")
        execution = ExecutionSessionId("playwright-restart-execution")
        session_id = self.provider.open_session(tab, execution)
        old_resource_id = self.provider.resource_id({"session_id": str(session_id)})
        old_observation = self.provider.execute(
            self._invocation(
                session_id, execution, tool_name="browser_navigate_v1",
                arguments={"session_id": str(session_id), "url": self.url},
            ),
            before_side_effect=lambda: None,
            side_effect_guard=lambda: self._guard(lambda: None, []),
        )

        # A new provider instance represents a process restart. Even if a caller
        # reuses the old opaque session ID, its new isolated context must receive
        # a distinct durable resource identity and must not inherit observations.
        # Playwright's synchronous API permits only one active runtime per
        # thread; close the old provider before constructing its replacement.
        self.provider.close()
        restarted = PlaywrightBrowserProvider(
            allowed_origins=(self.origin,), headless=True,
        )
        try:
            restarted_session = restarted.open_session(tab, execution, session_id=session_id)
            new_resource_id = restarted.resource_id({"session_id": str(restarted_session)})
            self.assertEqual(restarted_session, session_id)
            self.assertNotEqual(new_resource_id, old_resource_id)

            stale_invocation = SimpleNamespace(
                tool_name="browser_inspect_v1",
                arguments={
                    "session_id": str(restarted_session),
                    "expected_revision": old_observation["revision"],
                    "expected_snapshot_hash": old_observation["snapshot_hash"],
                },
                resource_id=str(new_resource_id),
                execution_session_id=str(execution),
                deadline_at=datetime.now(timezone.utc) + timedelta(seconds=15),
                is_cancelled=lambda: False,
                tab_id=old_observation["tab_id"],
                origin=old_observation["origin"],
                observation_id=old_observation["observation_id"],
                observation_version=old_observation["revision"],
                observed_at=datetime.fromisoformat(old_observation["observed_at"]),
            )
            with self.assertRaises(BrowserObservationMismatch):
                restarted.execute(
                    stale_invocation,
                    before_side_effect=lambda: self.fail(
                        "stale observation must be rejected before side-effect boundary"
                    ),
                    side_effect_guard=lambda: self.fail(
                        "stale observation must not enter the side-effect guard"
                    ),
                )
            self.assertIsNone(
                restarted._sessions[str(restarted_session)].state.current_observation
            )
        finally:
            restarted.close()


    def test_navigation_timeout_after_remote_request_is_bounded_and_observationless(self):
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

        self.provider.close()
        self.provider = PlaywrightBrowserProvider(
            allowed_origins=(self.origin,),
            headless=True,
            action_timeout_ms=100,
        )
        _FixtureHandler.slow_navigation_started.clear()
        tab_id = TabId("playwright-timeout-tab")
        execution_session_id = ExecutionSessionId("playwright-timeout-execution")
        session_id = self.provider.open_session(tab_id, execution_session_id)
        invocation = self._invocation(
            session_id,
            execution_session_id,
            tool_name="browser_navigate_v1",
            arguments={
                "session_id": str(session_id),
                "url": self.origin + "/slow-navigation",
            },
        )
        guard_entries = []
        with self.assertRaises(PlaywrightTimeoutError):
            self.provider.execute(
                invocation,
                before_side_effect=lambda: None,
                side_effect_guard=lambda: self._guard(
                    lambda: None, guard_entries,
                ),
            )

        self.assertTrue(
            _FixtureHandler.slow_navigation_started.wait(timeout=2),
            "the remote fixture must receive the navigation before timeout",
        )
        self.assertEqual(guard_entries, [True])
        session = self.provider._sessions[str(session_id)]
        self.assertIsNone(session.state.current_observation)



if __name__ == "__main__":
    unittest.main()
