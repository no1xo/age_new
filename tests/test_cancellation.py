import unittest
from datetime import datetime, timedelta, timezone

from age_new.cancellation import CancellationToken, InferenceCancelled


class CancellationTokenTests(unittest.TestCase):
    def test_cancellation_is_one_way_and_preserves_first_reason(self):
        token = CancellationToken()
        self.assertFalse(token.is_cancelled)
        self.assertIsNone(token.reason)
        self.assertTrue(token.cancel("user requested stop"))
        self.assertFalse(token.cancel("second reason"))
        self.assertTrue(token.is_cancelled)
        self.assertEqual(token.reason, "user requested stop")
        with self.assertRaisesRegex(InferenceCancelled, "user requested stop"):
            token.raise_if_cancelled()

    def test_empty_reason_is_rejected(self):
        with self.assertRaises(ValueError):
            CancellationToken().cancel("  ")


if __name__ == "__main__":
    unittest.main()
