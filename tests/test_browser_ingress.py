import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from age_new.browser_ingress import (
    BrowserIngressError,
    BrowserObservationIngress,
)
from age_new.persistence import SQLiteDatabase


class BrowserObservationIngressTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = SQLiteDatabase(Path(self.temp_dir.name) / "age-new.sqlite3")
        self.database.initialize()
        self.ingress = BrowserObservationIngress(
            self.database,
            extension_id="a" * 32,
            pairing_token="pairing-token-" + "b" * 48,
        )
        self.payload = {
            "browser_session_id": "c" * 32,
            "tab_id": "browser-tab-7",
            "page_id": "document-1",
            "origin": "https://example.com",
            "page_url": "https://example.com/chat",
            "sequence": 1,
            "revision": 1,
            "reason": "output_change",
            "observed_at": datetime.now(timezone.utc).isoformat(),
            "slots": [
                {
                    "slot_ref": "slot-1",
                    "kind": "input",
                    "role": "input",
                    "label": "Password",
                    "text": "[REDACTED]",
                    "sensitive": True,
                },
                {
                    "slot_ref": "slot-2",
                    "kind": "output",
                    "role": "output",
                    "label": "Assistant response",
                    "text": "Ready",
                    "sensitive": False,
                },
            ],
        }

    def tearDown(self):
        self.temp_dir.cleanup()

    def accept(self, payload=None, *, origin=None, authorization=None, ingress=None):
        return (ingress or self.ingress).accept(
            self.payload if payload is None else payload,
            origin=origin or "chrome-extension://" + "a" * 32,
            authorization=authorization or "Bearer " + "pairing-token-" + "b" * 48,
        )

    def test_authenticated_observation_is_durably_appended_with_redaction(self):
        observation = self.accept()
        self.assertEqual(observation.sequence, 1)
        with self.database.transaction() as unit:
            row = unit.connection.execute(
                "SELECT payload_json FROM events WHERE event_type = ?",
                ("browser.observation_received",),
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertNotIn("password-value", row["payload_json"])
        self.assertIn("[REDACTED]", row["payload_json"])

    def test_freshness_survives_ingress_reconstruction(self):
        self.accept()
        restarted = BrowserObservationIngress(
            self.database,
            extension_id="a" * 32,
            pairing_token="pairing-token-" + "b" * 48,
        )
        with self.assertRaisesRegex(ValueError, "sequence is duplicate or stale"):
            self.accept(ingress=restarted)

    def test_rejects_wrong_extension_origin_and_pairing_credential(self):
        with self.assertRaisesRegex(BrowserIngressError, "untrusted_extension_origin"):
            self.ingress.accept(
                self.payload,
                origin="chrome-extension://" + "d" * 32,
                authorization="Bearer " + "pairing-token-" + "b" * 48,
            )
        with self.assertRaisesRegex(BrowserIngressError, "invalid_pairing_credential"):
            self.ingress.accept(
                self.payload,
                origin="chrome-extension://" + "a" * 32,
                authorization="Bearer wrong",
            )

    def test_rejects_unredacted_sensitive_slot(self):
        payload = dict(self.payload)
        payload["slots"] = [dict(self.payload["slots"][0], text="actual-secret", sensitive=False)]
        with self.assertRaisesRegex(BrowserIngressError, "invalid_observation_payload"):
            self.accept(payload)

    def test_rejects_unknown_fields_and_invalid_session_identity(self):
        payload = dict(self.payload, untrusted_extra="value")
        with self.assertRaisesRegex(BrowserIngressError, "invalid_observation_schema"):
            self.accept(payload)
        payload = dict(self.payload, browser_session_id="not-a-session")
        with self.assertRaisesRegex(BrowserIngressError, "invalid_browser_session_id"):
            self.accept(payload)


if __name__ == "__main__":
    unittest.main()
