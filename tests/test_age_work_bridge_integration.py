"""Cross-repository contract test against the real Age New browser ingress.

The test imports the production Age Work bridge module from a pinned checkout,
starts the real Age New HTTP ingress, and verifies durable Event Store,
Context Graph, and Tab Agent effects. It does not emulate browser actions.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest

from age_new.agent_runtime import AgentRuntime
from age_new.domain.agents import AgentState
from age_new.domain.ids import ConversationId, TabId, WorkspaceId
from age_new.domain.graph import ScopeRef, ScopeType
from age_new.persistence import SQLiteDatabase, TombstoneJournal


AGE_WORK_BRIDGE_MODULE = os.environ.get("AGE_WORK_BRIDGE_MODULE")
EXTENSION_ID = "a" * 32
PAIRING_TOKEN = "age-work-integration-" + "b" * 48
WORKSPACE_ID = "workspace-age-work-integration"
BROWSER_SESSION_ID = "c" * 32


@unittest.skipUnless(
    shutil.which("node") and AGE_WORK_BRIDGE_MODULE
    and Path(AGE_WORK_BRIDGE_MODULE).is_file(),
    "requires Node.js and a checked-out Age Work bridge module",
)
class AgeWorkBridgeRealIngressTests(unittest.TestCase):
    def test_production_bridge_persists_observation_and_suspends_tab_agent(self):
        with tempfile.TemporaryDirectory(prefix="age-work-ingress-e2e-") as temporary:
            root = Path(temporary)
            database_dir = root / "database"
            journal_dir = root / "journal"
            database_dir.mkdir()
            journal_dir.mkdir()
            database_path = database_dir / "age-new.sqlite3"
            journal_path = journal_dir / "tombstones.jsonl"

            journal = TombstoneJournal(journal_path)
            journal.initialize()

            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                port = listener.getsockname()[1]

            environment = os.environ.copy()
            environment.update({
                "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
                "AGE_NEW_DB_PATH": str(database_path),
                "AGE_NEW_TOMBSTONE_JOURNAL_PATH": str(journal_path),
                "AGE_NEW_EXTENSION_ID": EXTENSION_ID,
                "AGE_NEW_BROWSER_BRIDGE_TOKEN": PAIRING_TOKEN,
                "AGE_NEW_WORKSPACE_ID": WORKSPACE_ID,
                "AGE_NEW_BROWSER_BRIDGE_PORT": str(port),
            })
            server = subprocess.Popen(
                [sys.executable, "-m", "age_new.browser_ingress"],
                env=environment,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                self._wait_for_server(server, port)

                node_script = r"""
import { pathToFileURL } from "node:url";
const bridge = await import(pathToFileURL(process.env.AGE_WORK_BRIDGE_MODULE));
const extensionOrigin = "chrome-extension://" + "a".repeat(32);
const settings = {
  age_new_enabled: true,
  age_new_port: Number(process.env.AGE_NEW_BROWSER_BRIDGE_PORT),
  age_new_token: process.env.AGE_NEW_BROWSER_BRIDGE_TOKEN,
};
const page = {
  origin: "https://example.com",
  page_url: "https://example.com/chat?private_query=must-not-persist#private-fragment",
  session_id: "c".repeat(32),
  sequence: 1,
  revision: 1,
  reason: "output_change",
  conversation_ref: "thread-123",
  slots: [
    { id: "slot-1", kind: "input", role: "input", label: "[REDACTED]", text: "[REDACTED]" },
    { id: "slot-2", kind: "output", role: "output", label: "Assistant response", text: "Ready" },
  ],
};
const sender = { tab: { id: 7 }, documentId: "doc-uuid-1" };
// Chromium supplies Origin for extension fetches. Node's fetch does not, so
// reproduce that transport header while retaining the production bridge code.
const extensionFetch = (url, options) => fetch(url, {
  ...options,
  headers: { ...options.headers, Origin: extensionOrigin },
});
const observation = await bridge.sendAgeNewObservation(
  page, sender, settings, extensionFetch,
);
if (observation?.accepted !== true) throw new Error("real_ingress_observation_not_accepted");
let staleRejected = false;
try {
  await bridge.sendAgeNewObservation(page, sender, settings, extensionFetch);
} catch (error) {
  staleRejected = error?.message === "age_new_ingress_http_409";
}
if (!staleRejected) throw new Error("stale_observation_was_not_rejected");
const closed = await bridge.sendAgeNewTabClosed(
  7, page.session_id, settings, extensionFetch,
);
if (closed?.accepted !== true || closed.suspended_agents !== "1")
  throw new Error("real_ingress_tab_close_not_acknowledged");
process.stdout.write(JSON.stringify({ observation, staleRejected, closed }));
"""
                node_environment = environment.copy()
                node_environment["AGE_WORK_BRIDGE_MODULE"] = str(
                    Path(AGE_WORK_BRIDGE_MODULE).resolve()
                )
                completed = subprocess.run(
                    ["node", "--input-type=module", "-e", node_script],
                    env=node_environment,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                self.assertEqual(
                    completed.returncode, 0,
                    "Age Work bridge failed against real ingress: "
                    + (completed.stderr or completed.stdout)[-6000:],
                )
                bridge_result = json.loads(completed.stdout)
                self.assertIs(bridge_result["observation"]["accepted"], True)
                self.assertIs(bridge_result["staleRejected"], True)
                self.assertEqual(bridge_result["closed"]["suspended_agents"], "1")
            finally:
                server.terminate()
                try:
                    stdout, stderr = server.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    server.kill()
                    stdout, stderr = server.communicate(timeout=5)
                if server.returncode not in (0, -15):
                    self.fail(
                        "Age New ingress process failed: "
                        + (stderr or stdout)[-4000:]
                    )

            database = SQLiteDatabase(
                database_path, tombstone_journal=journal,
            )
            database.initialize()
            workspace_id = WorkspaceId(WORKSPACE_ID)
            tab_id = TabId("chrome-tab-7")
            with database.transaction() as unit:
                events = unit.connection.execute(
                    "SELECT event_type, payload_json, conversation_id "
                    "FROM events WHERE workspace_id = ? ORDER BY rowid",
                    (WORKSPACE_ID,),
                ).fetchall()
                event_types = [row["event_type"] for row in events]
                observation_rows = [
                    row for row in events
                    if row["event_type"] == "browser.observation_received"
                ]
                self.assertEqual(len(observation_rows), 1)
                self.assertIn("browser.tab_closed", event_types)
                self.assertFalse(any(
                    "browser.action" in event_type for event_type in event_types
                ), "an observation must never be represented as an executed browser action")
                serialized = observation_rows[0]["payload_json"]
                self.assertNotIn("private_query", serialized)
                self.assertNotIn("private-fragment", serialized)
                self.assertNotIn("thread-123", serialized)
                self.assertIn("[REDACTED]", serialized)
                conversation_id = ConversationId(
                    observation_rows[0]["conversation_id"]
                )
                graph_nodes = unit.graph.list_nodes(
                    unit.connection,
                    ScopeRef(ScopeType.WORKSPACE, workspace_id),
                )
                graph_types = {node.node_type.value for node in graph_nodes}
                self.assertTrue({"BrowserTab", "Page", "Observation", "Conversation"} <= graph_types)

            agents = AgentRuntime(database).list_agents(
                workspace_id, tab_id, conversation_id,
            )
            self.assertEqual(len(agents), 1)
            self.assertTrue(agents[0].agent.contract.is_primary)
            self.assertEqual(agents[0].agent.state, AgentState.SUSPENDED)

    def _wait_for_server(self, process: subprocess.Popen, port: int) -> None:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if process.poll() is not None:
                stdout, stderr = process.communicate()
                self.fail(
                    "Age New ingress exited before readiness: "
                    + (stderr or stdout)[-4000:]
                )
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    return
            except OSError:
                time.sleep(0.1)
        self.fail("Age New browser ingress did not become ready")


if __name__ == "__main__":
    unittest.main()
