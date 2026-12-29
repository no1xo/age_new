import unittest

from age_new.domain import AcceptanceCriterion, Task, TaskContract, TaskId, TaskPriority, WorkspaceId

from age_new.fair_scheduler import (
    DuplicateScheduledTask,
    FairTaskScheduler,
    PriorityClass,
    SchedulerQueueFull,
)


class FakeClock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class FairTaskSchedulerTests(unittest.TestCase):
    @staticmethod
    def make_task(task_id, workspace_id, priority):
        return Task(TaskContract(
            TaskId(task_id),
            WorkspaceId(workspace_id),
            f"Run {task_id}",
            "Fair scheduler contract mapping",
            (AcceptanceCriterion("required", "Complete", ("test",)),),
            priority=priority,
        ))

    def setUp(self):
        self.clock = FakeClock()
        self.scheduler = FairTaskScheduler(
            max_queue_size=5,
            aging_interval_seconds=10,
            clock=self.clock,
        )

    def test_durable_task_priority_and_workspace_feed_scheduler(self):
        normal = self.make_task("normal-task", "workspace-a", TaskPriority.NORMAL)
        critical = self.make_task("critical-task", "workspace-b", TaskPriority.CRITICAL)
        self.scheduler.enqueue_task(normal)
        self.scheduler.enqueue_task(critical)
        selected = self.scheduler.dequeue()
        self.assertEqual(selected.task_id, "critical-task")
        self.assertEqual(selected.workspace_id, "workspace-b")

    def test_priority_classes_order_ready_work(self):
        self.scheduler.enqueue("normal", "w1", PriorityClass.NORMAL)
        self.scheduler.enqueue("critical", "w1", PriorityClass.CRITICAL)
        self.scheduler.enqueue("high", "w1", PriorityClass.HIGH)
        self.assertEqual(
            [self.scheduler.dequeue().task_id for _ in range(3)],
            ["critical", "high", "normal"],
        )

    def test_workspace_round_robin_prevents_single_workspace_monopoly(self):
        self.scheduler.enqueue("a1", "workspace-a")
        self.scheduler.enqueue("a2", "workspace-a")
        self.scheduler.enqueue("b1", "workspace-b")
        self.scheduler.enqueue("c1", "workspace-c")
        self.assertEqual(
            [self.scheduler.dequeue().task_id for _ in range(4)],
            ["a1", "b1", "c1", "a2"],
        )

    def test_aging_promotes_background_work_ahead_of_new_normal_work(self):
        self.scheduler.enqueue("old-background", "w1", PriorityClass.BACKGROUND)
        self.clock.advance(30)
        self.scheduler.enqueue("new-normal", "w2", PriorityClass.NORMAL)
        self.assertEqual(self.scheduler.dequeue().task_id, "old-background")

    def test_aging_caps_at_critical_and_fifo_breaks_ties(self):
        self.scheduler.enqueue("old", "w1", PriorityClass.BACKGROUND)
        self.clock.advance(100)
        self.scheduler.enqueue("new-critical", "w2", PriorityClass.CRITICAL)
        self.assertEqual(self.scheduler.dequeue().task_id, "old")

    def test_queue_is_bounded_and_duplicate_enqueue_is_rejected(self):
        self.scheduler.enqueue("one", "w1")
        with self.assertRaises(DuplicateScheduledTask):
            self.scheduler.enqueue("one", "w1")
        for task_id in ("two", "three", "four", "five"):
            self.scheduler.enqueue(task_id, "w1")
        with self.assertRaises(SchedulerQueueFull):
            self.scheduler.enqueue("six", "w1")
        self.assertEqual(len(self.scheduler), 5)

    def test_cancel_is_idempotent_and_unknown_task_is_safe(self):
        self.scheduler.enqueue("one", "w1")
        self.assertTrue(self.scheduler.cancel("one"))
        self.assertFalse(self.scheduler.cancel("one"))
        self.assertIsNone(self.scheduler.dequeue())

    def test_invalid_clock_and_configuration_fail_closed(self):
        with self.assertRaises(ValueError):
            FairTaskScheduler(max_queue_size=0, aging_interval_seconds=1, clock=self.clock)
        with self.assertRaises(ValueError):
            FairTaskScheduler(max_queue_size=1, aging_interval_seconds=0, clock=self.clock)
        broken = FairTaskScheduler(
            max_queue_size=1, aging_interval_seconds=1, clock=lambda: float("nan"),
        )
        with self.assertRaises(ValueError):
            broken.enqueue("task", "workspace")


if __name__ == "__main__":
    unittest.main()
