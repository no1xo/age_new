import unittest

from age_new.domain import TaskId
from age_new.cancellation import CancellationToken, InferenceCancelled
from age_new.task_cancellation import (
    TaskCancelled, TaskCancellationRegistry, TaskCancellationToken,
)


class TaskCancellationRegistryTests(unittest.TestCase):
    def setUp(self):
        self.registry = TaskCancellationRegistry()
        self.task_id = TaskId("task-1")

    def test_register_is_idempotent_and_cancel_is_one_way(self):
        first = self.registry.register(self.task_id)
        second = self.registry.register(self.task_id)
        self.assertIs(first, second)
        self.assertEqual(self.registry.active_count, 1)
        self.assertTrue(self.registry.cancel(self.task_id, reason="task_state_cancelled"))
        self.assertFalse(self.registry.cancel(self.task_id, reason="later_reason"))
        self.assertTrue(first.is_cancelled)
        self.assertEqual(first.reason, "task_state_cancelled")
        with self.assertRaisesRegex(TaskCancelled, "task_state_cancelled"):
            first.raise_if_cancelled()

    def test_task_token_links_caller_inference_cancellation(self):
        upstream = CancellationToken()
        token = self.registry.register(self.task_id, linked_token=upstream)
        self.assertIsInstance(token, CancellationToken)
        self.assertFalse(token.is_cancelled)
        upstream.cancel("caller_cancelled")
        self.assertTrue(token.is_cancelled)
        self.assertEqual(token.reason, "caller_cancelled")
        with self.assertRaisesRegex(InferenceCancelled, "caller_cancelled"):
            token.raise_if_cancelled()

    def test_cancel_without_registered_worker_does_not_retain_task_state(self):
        self.assertFalse(self.registry.cancel(self.task_id, reason="task_state_failed"))
        self.assertEqual(self.registry.active_count, 0)

    def test_unregister_requires_the_current_token_identity(self):
        token = self.registry.register(self.task_id)
        stale = TaskCancellationToken()
        self.assertFalse(self.registry.unregister(self.task_id, stale))
        self.assertEqual(self.registry.active_count, 1)
        self.assertTrue(self.registry.unregister(self.task_id, token))
        self.assertEqual(self.registry.active_count, 0)

    def test_unregistered_token_is_not_reused_for_a_new_attempt(self):
        first = self.registry.register(self.task_id)
        first.cancel("attempt_finished")
        self.assertTrue(self.registry.unregister(self.task_id, first))
        second = self.registry.register(self.task_id)
        self.assertIsNot(first, second)
        self.assertFalse(second.is_cancelled)

    def test_invalid_cancellation_reason_is_rejected(self):
        token = self.registry.register(self.task_id)
        with self.assertRaises(ValueError):
            token.cancel(" ")


if __name__ == "__main__":
    unittest.main()
