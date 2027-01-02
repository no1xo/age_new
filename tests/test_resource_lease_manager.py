import tempfile
import threading
import unittest
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from age_new.agent_runtime import AgentRuntime
from age_new.domain import (
    AcceptanceCriterion, AgentId, AttemptId, ConversationId, DomainEvent,
    ExecutionSessionId, ResourceAccessMode, ResourceId, ResourceKind,
    Task, TaskContract, TaskId, TaskState, TabId, WorkspaceId,
)
from age_new.domain.resource_leases import CHROMIUM_BROWSER_RESOURCE_ID
from age_new.persistence import SQLiteDatabase
from age_new.local_file_adapter import LocalWorkspaceFileAdapter
from age_new.resource_lease_manager import (
    CredentialRevoked, ResourceLeaseConflict, ResourceLeaseManager, ResourceLeaseRequest,
    StaleResourceLease,
)
from age_new.task_assignment import TaskAssignmentService
from age_new.task_leases import TaskLeaseManager


class ResourceLeaseManagerTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = SQLiteDatabase(Path(self.temp_dir.name) / "resources.sqlite3")
        self.database.initialize()
        self.now = datetime.now(timezone.utc) + timedelta(seconds=10)
        self.workspace_id = WorkspaceId("workspace-1")
        self.agent_runtime = AgentRuntime(self.database)
        self.assignment_service = TaskAssignmentService(
            self.database, clock=lambda: self.now,
        )
        self.manager = ResourceLeaseManager(
            self.database, clock=lambda: self.now + timedelta(seconds=1),
            max_ttl_seconds=120, max_resources_per_request=8,
        )

    def tearDown(self):
        self.temp_dir.cleanup()

    @contextmanager
    def advance_clock_after_transaction_lock(self, seconds):
        original = self.database.transaction

        @contextmanager
        def delayed_transaction():
            with original() as unit_of_work:
                self.now += timedelta(seconds=seconds)
                yield unit_of_work

        self.database.transaction = delayed_transaction
        try:
            yield
        finally:
            self.database.transaction = original

    def assigned_task(self, suffix, *, workspace_id=None, deadline=None):
        workspace = workspace_id or self.workspace_id
        agent = self.agent_runtime.ensure_primary_agent(
            workspace, TabId(f"tab-{suffix}"), ConversationId(f"conversation-{suffix}"),
        )
        task_id = TaskId(f"task-{suffix}")
        task = Task(
            TaskContract(
                task_id=task_id,
                workspace_id=workspace,
                goal=f"Resource lease task {suffix}",
                scope="Shared/exclusive resource arbitration tests",
                deadline=deadline,
                acceptance_criteria=(
                    AcceptanceCriterion("required", "Task completes", ("test",)),
                ),
            ),
        )
        with self.database.transaction() as unit_of_work:
            unit_of_work.create_task(
                task,
                DomainEvent.now(
                    event_type="task.created", sequence=1,
                    payload={"state": task.state.value},
                    task_id=task_id, workspace_id=workspace,
                ),
            )
        for state in (TaskState.PLANNED, TaskState.READY):
            with self.database.transaction() as unit_of_work:
                current = unit_of_work.get_task(task_id)
                updated = current.task.transition(state, at=self.now - timedelta(seconds=2))
                unit_of_work.update_task(
                    updated,
                    DomainEvent.now(
                        event_type="task.state_changed",
                        sequence=unit_of_work.next_task_event_sequence(task_id),
                        payload={"state": updated.state.value},
                        task_id=task_id, workspace_id=workspace,
                    ),
                    expected_version=current.version,
                )
        return self.assignment_service.assign(
            task_id, agent.agent.contract.agent_id,
            AttemptId(f"attempt-{suffix}"),
            ExecutionSessionId(f"session-{suffix}"),
            lease_ttl_seconds=90,
        )

    def request(self, resource_id, mode, kind=ResourceKind.FILE):
        return ResourceLeaseRequest(ResourceId(resource_id), kind, mode)

    def acquire(self, assignment, request, *, ttl=30):
        lease = assignment.lease.lease
        return self.manager.acquire(
            assignment.task.task.contract.task_id,
            assignment.agent.agent.contract.agent_id,
            lease.attempt_id,
            lease.execution_session_id,
            lease.lease_id,
            lease.fencing_token,
            request,
            ttl_seconds=ttl,
        )

    def test_resource_acquisition_rechecks_task_deadline_after_writer_lock_wait(self):
        assignment = self.assigned_task(
            "deadline-lock-wait", deadline=self.now + timedelta(seconds=2),
        )
        request = self.request("deadline-resource", ResourceAccessMode.EXCLUSIVE)
        with self.advance_clock_after_transaction_lock(3):
            with self.assertRaisesRegex(ValueError, "expired"):
                self.acquire(assignment, request)
        with self.database.transaction() as unit_of_work:
            leases = unit_of_work.active_resource_leases_for_task(
                assignment.task.task.contract.task_id,
            )
        self.assertEqual(leases, ())

    def test_chromium_browser_resource_is_exclusive_across_age_work_and_cua(self):
        age_work_task = self.assigned_task("age-work-chromium")
        cua_task = self.assigned_task("cua-chromium")
        shared_request = self.request(
            CHROMIUM_BROWSER_RESOURCE_ID.value,
            ResourceAccessMode.EXCLUSIVE,
            ResourceKind.DESKTOP,
        )
        self.acquire(age_work_task, shared_request)
        with self.assertRaises(ResourceLeaseConflict):
            self.acquire(cua_task, shared_request)

    def test_publication_guard_rejects_pending_or_revoked_credential(self):
        assignment = self.assigned_task("credential-revocation-fence")
        resource = self.acquire(
            assignment,
            self.request("credential-revocation-target", ResourceAccessMode.EXCLUSIVE),
        )
        task_lease = assignment.lease.lease
        credential_ref = "b" * 64
        with self.database.transaction() as unit_of_work:
            unit_of_work.set_credential_revocation_state(
                credential_ref, "pending", at=self.now,
            )

        with self.assertRaises(CredentialRevoked):
            with self.manager.publication_guard(
                resource.lease.lease_id,
                resource.lease.fencing_token,
                task_lease.lease_id,
                task_lease.fencing_token,
                credential_ref=credential_ref,
            ):
                self.fail("revoked credential entered the provider side-effect boundary")

        with self.database.transaction() as unit_of_work:
            unit_of_work.set_credential_revocation_state(
                credential_ref, "revoked", at=self.now + timedelta(seconds=1),
            )
        with self.assertRaises(CredentialRevoked):
            with self.manager.publication_guard(
                resource.lease.lease_id,
                resource.lease.fencing_token,
                task_lease.lease_id,
                task_lease.fencing_token,
                credential_ref=credential_ref,
            ):
                self.fail("revoked credential entered the provider side-effect boundary")

    def test_publication_guard_orders_file_publish_before_concurrent_lease_release(self):
        assignment = self.assigned_task("publication-fence")
        resource = self.acquire(
            assignment,
            self.request("publication-target", ResourceAccessMode.EXCLUSIVE),
        )
        task_lease = assignment.lease.lease
        target_root = Path(self.temp_dir.name) / "workspace"
        target_root.mkdir(mode=0o700)
        adapter = LocalWorkspaceFileAdapter(target_root, max_file_bytes=1024)

        release_started = threading.Event()
        release_completed = threading.Event()
        release_errors = []
        release_threads = []

        def revoke_lease():
            release_started.set()
            try:
                self.manager.release(resource.lease.lease_id, resource.lease.fencing_token)
            except BaseException as error:
                release_errors.append(error)
            finally:
                release_completed.set()

        real_link = __import__("os").link

        def race_release_at_publish(*args, **kwargs):
            worker = threading.Thread(target=revoke_lease)
            worker.start()
            release_threads.append(worker)
            self.assertTrue(release_started.wait(2))
            # The release uses an independent SQLite connection and must not
            # commit while the publication guard owns BEGIN IMMEDIATE.
            self.assertFalse(release_completed.wait(0.2))
            return real_link(*args, **kwargs)

        payload = b"fenced-publication"
        request_hash = adapter.write_request_sha256("result.bin", payload)
        guard = lambda: self.manager.publication_guard(
            resource.lease.lease_id,
            resource.lease.fencing_token,
            task_lease.lease_id,
            task_lease.fencing_token,
        )
        try:
            with patch("age_new.local_file_adapter.os.link", side_effect=race_release_at_publish):
                result = adapter.write_file(
                    "result.bin",
                    payload,
                    expected_request_sha256=request_hash,
                    before_publish=lambda: None,
                    publication_guard=guard,
                )
        finally:
            adapter.close()

        for worker in release_threads:
            worker.join(5)
            self.assertFalse(worker.is_alive())
        self.assertTrue(release_completed.is_set())
        self.assertTrue(result.created)
        self.assertEqual((target_root / "result.bin").read_bytes(), payload)
        self.assertEqual(release_errors, [])
        with self.database.transaction() as unit_of_work:
            final_lease = unit_of_work.get_resource_lease(resource.lease.lease_id)
        self.assertEqual(final_lease.lease.status.value, "released")

    def test_publication_guard_serializes_against_task_lease_revocation(self):
        assignment = self.assigned_task("publication-task-fence")
        resource = self.acquire(
            assignment,
            self.request("publication-task-target", ResourceAccessMode.EXCLUSIVE),
        )
        task_lease = assignment.lease.lease
        target_root = Path(self.temp_dir.name) / "task-workspace"
        target_root.mkdir(mode=0o700)
        adapter = LocalWorkspaceFileAdapter(target_root, max_file_bytes=1024)
        task_manager = TaskLeaseManager(
            self.database, clock=lambda: self.now + timedelta(seconds=1),
        )

        revoke_started = threading.Event()
        revoke_completed = threading.Event()
        revoke_errors = []
        revoke_threads = []

        def revoke_task_lease():
            revoke_started.set()
            try:
                task_manager.release(task_lease.lease_id, task_lease.fencing_token)
            except BaseException as error:
                revoke_errors.append(error)
            finally:
                revoke_completed.set()

        real_link = __import__("os").link

        def race_task_revoke_at_publish(*args, **kwargs):
            worker = threading.Thread(target=revoke_task_lease)
            worker.start()
            revoke_threads.append(worker)
            self.assertTrue(revoke_started.wait(2))
            self.assertFalse(revoke_completed.wait(0.2))
            return real_link(*args, **kwargs)

        payload = b"task-fenced-publication"
        try:
            with patch("age_new.local_file_adapter.os.link", side_effect=race_task_revoke_at_publish):
                result = adapter.write_file(
                    "result.bin",
                    payload,
                    expected_request_sha256=adapter.write_request_sha256("result.bin", payload),
                    before_publish=lambda: None,
                    publication_guard=lambda: self.manager.publication_guard(
                        resource.lease.lease_id,
                        resource.lease.fencing_token,
                        task_lease.lease_id,
                        task_lease.fencing_token,
                    ),
                )
        finally:
            adapter.close()

        for worker in revoke_threads:
            worker.join(5)
            self.assertFalse(worker.is_alive())
        self.assertTrue(revoke_completed.is_set())
        self.assertEqual(revoke_errors, [])
        self.assertTrue(result.created)
        self.assertEqual((target_root / "result.bin").read_bytes(), payload)
        with self.database.transaction() as unit_of_work:
            final_task_lease = unit_of_work.get_task_lease(task_lease.lease_id)
            final_resource_lease = unit_of_work.get_resource_lease(resource.lease.lease_id)
        self.assertEqual(final_task_lease.lease.status.value, "released")
        self.assertEqual(final_resource_lease.lease.status.value, "revoked")

    def test_publication_guard_rejects_lease_revoked_before_publish(self):
        assignment = self.assigned_task("publication-stale")
        resource = self.acquire(
            assignment,
            self.request("publication-stale-target", ResourceAccessMode.EXCLUSIVE),
        )
        task_lease = assignment.lease.lease
        self.manager.release(resource.lease.lease_id, resource.lease.fencing_token)

        target_root = Path(self.temp_dir.name) / "stale-workspace"
        target_root.mkdir(mode=0o700)
        payload = b"must-not-publish"
        with LocalWorkspaceFileAdapter(target_root, max_file_bytes=1024) as adapter:
            with self.assertRaises(StaleResourceLease):
                adapter.write_file(
                    "result.bin",
                    payload,
                    expected_request_sha256=adapter.write_request_sha256("result.bin", payload),
                    before_publish=lambda: None,
                    publication_guard=lambda: self.manager.publication_guard(
                        resource.lease.lease_id,
                        resource.lease.fencing_token,
                        task_lease.lease_id,
                        task_lease.fencing_token,
                    ),
                )
        self.assertFalse((target_root / "result.bin").exists())

    def test_shared_read_leases_coexist_with_distinct_fencing_tokens(self):
        first = self.assigned_task("shared-1")
        second = self.assigned_task("shared-2")
        request = self.request("workspace-file-1", ResourceAccessMode.SHARED_READ)
        one = self.acquire(first, request)
        two = self.acquire(second, request)
        self.assertEqual(one.lease.access_mode, ResourceAccessMode.SHARED_READ)
        self.assertEqual(two.lease.access_mode, ResourceAccessMode.SHARED_READ)
        self.assertEqual((one.lease.fencing_token, two.lease.fencing_token), (1, 2))
        for assignment, record in ((first, one), (second, two)):
            self.assertEqual(
                self.manager.validate(
                    record.lease.lease_id, record.lease.fencing_token,
                    assignment.lease.lease.lease_id,
                    assignment.lease.lease.fencing_token,
                ).lease.lease_id,
                record.lease.lease_id,
            )

    def test_exclusive_lease_conflicts_with_shared_and_exclusive_owners(self):
        first = self.assigned_task("exclusive-1")
        second = self.assigned_task("exclusive-2")
        third = self.assigned_task("exclusive-3")
        resource = self.request("terminal-1", ResourceAccessMode.EXCLUSIVE, ResourceKind.TERMINAL)
        self.acquire(first, resource)
        with self.assertRaises(ResourceLeaseConflict):
            self.acquire(second, self.request("terminal-1", ResourceAccessMode.SHARED_READ, ResourceKind.TERMINAL))
        with self.assertRaises(ResourceLeaseConflict):
            self.acquire(third, resource)

    def test_shared_lease_conflicts_with_later_exclusive_lease(self):
        first = self.assigned_task("shared-conflict-1")
        second = self.assigned_task("shared-conflict-2")
        self.acquire(
            first, self.request("browser-tab-1", ResourceAccessMode.SHARED_READ, ResourceKind.BROWSER_TAB),
        )
        with self.assertRaises(ResourceLeaseConflict):
            self.acquire(
                second, self.request("browser-tab-1", ResourceAccessMode.EXCLUSIVE, ResourceKind.BROWSER_TAB),
            )

    def test_identical_owner_request_is_idempotent(self):
        assignment = self.assigned_task("idempotent")
        request = self.request("worktree-1", ResourceAccessMode.EXCLUSIVE, ResourceKind.WORKTREE)
        first = self.acquire(assignment, request)
        second = self.acquire(assignment, request)
        self.assertEqual(first.lease.lease_id, second.lease.lease_id)
        self.assertEqual(first.lease.fencing_token, second.lease.fencing_token)
        self.assertEqual(first.version, second.version)

    def test_multi_resource_acquisition_is_sorted_and_atomic_on_conflict(self):
        first = self.assigned_task("multi-owner")
        second = self.assigned_task("multi-contender")
        held = self.acquire(
            first, self.request("resource-z", ResourceAccessMode.EXCLUSIVE),
        )
        with self.assertRaises(ResourceLeaseConflict):
            self.manager.acquire_many(
                second.task.task.contract.task_id,
                second.agent.agent.contract.agent_id,
                second.lease.lease.attempt_id,
                second.lease.lease.execution_session_id,
                second.lease.lease.lease_id,
                second.lease.lease.fencing_token,
                (
                    self.request("resource-a", ResourceAccessMode.EXCLUSIVE),
                    self.request("resource-z", ResourceAccessMode.EXCLUSIVE),
                ),
            )
        with self.database.transaction() as unit_of_work:
            self.assertEqual(
                unit_of_work.active_resource_leases(
                    self.workspace_id, ResourceId("resource-a"),
                ),
                (),
            )
            self.assertEqual(
                len(unit_of_work.active_resource_leases(
                    self.workspace_id, ResourceId("resource-z"),
                )),
                1,
            )
        self.assertEqual(held.lease.resource_id, ResourceId("resource-z"))

        ordered = self.manager.acquire_many(
            second.task.task.contract.task_id,
            second.agent.agent.contract.agent_id,
            second.lease.lease.attempt_id,
            second.lease.lease.execution_session_id,
            second.lease.lease.lease_id,
            second.lease.lease.fencing_token,
            (
                self.request("resource-y", ResourceAccessMode.EXCLUSIVE),
                self.request("resource-x", ResourceAccessMode.EXCLUSIVE),
            ),
        )
        self.assertEqual(
            tuple(item.lease.resource_id for item in ordered),
            (ResourceId("resource-x"), ResourceId("resource-y")),
        )

    def test_expired_resource_lease_is_closed_before_reacquisition(self):
        first = self.assigned_task("expiry-1")
        second = self.assigned_task("expiry-2")
        old = self.acquire(
            first, self.request("expiring-file", ResourceAccessMode.EXCLUSIVE), ttl=2,
        )
        self.now += timedelta(seconds=3)
        new = self.acquire(
            second, self.request("expiring-file", ResourceAccessMode.EXCLUSIVE), ttl=20,
        )
        self.assertEqual(old.lease.fencing_token, 1)
        self.assertEqual(new.lease.fencing_token, 2)
        with self.database.transaction() as unit_of_work:
            old_record = unit_of_work.get_resource_lease(old.lease.lease_id)
        self.assertEqual(old_record.lease.status.value, "expired")

    def test_task_lease_loss_immediately_revokes_dependent_resource_lease(self):
        first = self.assigned_task("owner-lost")
        second = self.assigned_task("new-owner")
        resource = self.request("session-1", ResourceAccessMode.EXCLUSIVE, ResourceKind.EXECUTION_SESSION)
        old = self.acquire(first, resource)
        task_lease_manager = TaskLeaseManager(
            self.database, clock=lambda: self.now + timedelta(seconds=2),
        )
        task_lease_manager.release(
            first.lease.lease.lease_id, first.lease.lease.fencing_token,
        )
        with self.database.transaction() as unit_of_work:
            immediately_revoked = unit_of_work.get_resource_lease(old.lease.lease_id)
        self.assertEqual(immediately_revoked.lease.status.value, "revoked")
        with self.assertRaises(StaleResourceLease):
            self.manager.validate(
                old.lease.lease_id, old.lease.fencing_token,
                first.lease.lease.lease_id, first.lease.lease.fencing_token,
            )
        new = self.acquire(second, resource)
        self.assertEqual(new.lease.fencing_token, 2)
        with self.database.transaction() as unit_of_work:
            old_record = unit_of_work.get_resource_lease(old.lease.lease_id)
        self.assertEqual(old_record.lease.status.value, "revoked")


    def test_task_waiting_transition_atomically_revokes_resource_leases(self):
        assignment = self.assigned_task("waiting-owner")
        resource = self.acquire(
            assignment, self.request("waiting-file", ResourceAccessMode.EXCLUSIVE),
        )
        task_id = assignment.task.task.contract.task_id
        lease = assignment.lease.lease
        for state, offset in ((TaskState.RUNNING, 2), (TaskState.WAITING_USER, 3)):
            at = self.now + timedelta(seconds=offset)
            with self.database.transaction() as unit_of_work:
                current = unit_of_work.get_task(task_id)
                updated = current.task.transition(state, at=at)
                event = DomainEvent.now(
                    event_type="task.state_changed",
                    sequence=unit_of_work.next_task_event_sequence(task_id),
                    payload={"state": updated.state.value},
                    task_id=task_id,
                    workspace_id=self.workspace_id,
                )
                unit_of_work.update_task(
                    updated,
                    event,
                    expected_version=current.version,
                    lease_id=lease.lease_id,
                    fencing_token=lease.fencing_token,
                    lease_now=at,
                )
        with self.database.transaction() as unit_of_work:
            revoked = unit_of_work.get_resource_lease(resource.lease.lease_id)
        self.assertEqual(revoked.lease.status.value, "revoked")
        self.assertEqual(revoked.lease.fencing_token, resource.lease.fencing_token)

    def test_task_lease_expiry_scheduler_revokes_resource_leases(self):
        assignment = self.assigned_task("expiry-owner")
        resource = self.acquire(
            assignment, self.request("expiry-owned-file", ResourceAccessMode.EXCLUSIVE),
        )
        self.now += timedelta(seconds=100)
        task_lease_manager = TaskLeaseManager(
            self.database, clock=lambda: self.now,
        )
        expired = task_lease_manager.expire_due(limit=10)
        self.assertEqual(len(expired), 1)
        with self.database.transaction() as unit_of_work:
            revoked = unit_of_work.get_resource_lease(resource.lease.lease_id)
        self.assertEqual(revoked.lease.status.value, "revoked")

    def test_resource_kind_is_immutable_for_a_workspace_resource_id(self):
        first = self.assigned_task("kind-1")
        second = self.assigned_task("kind-2")
        self.acquire(
            first, self.request("same-resource", ResourceAccessMode.EXCLUSIVE, ResourceKind.FILE),
        )
        self.manager.release(
            self.manager.validate(
                self.acquire(
                    first, self.request("same-resource", ResourceAccessMode.EXCLUSIVE, ResourceKind.FILE),
                ).lease.lease_id,
                1,
                first.lease.lease.lease_id,
                first.lease.lease.fencing_token,
            ).lease.lease_id,
            1,
        )
        with self.assertRaises(ResourceLeaseConflict):
            self.acquire(
                second, self.request("same-resource", ResourceAccessMode.EXCLUSIVE, ResourceKind.TERMINAL),
            )

    def test_due_expiry_scheduler_is_bounded_and_emits_terminal_status(self):
        assignment = self.assigned_task("due-expiry")
        lease = self.acquire(
            assignment, self.request("due-resource", ResourceAccessMode.EXCLUSIVE), ttl=2,
        )
        self.now += timedelta(seconds=3)
        expired = self.manager.expire_due(limit=10)
        self.assertEqual(len(expired), 1)
        self.assertEqual(expired[0].lease.lease_id, lease.lease.lease_id)
        self.assertEqual(expired[0].lease.status.value, "expired")

    def test_concurrent_exclusive_acquisition_has_one_winner(self):
        first = self.assigned_task("race-1")
        second = self.assigned_task("race-2")
        request = self.request("race-resource", ResourceAccessMode.EXCLUSIVE)

        def attempt(assignment):
            try:
                return self.acquire(assignment, request)
            except ResourceLeaseConflict:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = tuple(pool.map(attempt, (first, second)))
        self.assertEqual(sum(result is not None for result in results), 1)
        with self.database.transaction() as unit_of_work:
            active = unit_of_work.active_resource_leases(
                self.workspace_id, ResourceId("race-resource"),
            )
        self.assertEqual(len(active), 1)

    def test_resource_identity_is_workspace_scoped(self):
        first = self.assigned_task("scope-1")
        second = self.assigned_task("scope-2", workspace_id=WorkspaceId("workspace-2"))
        resource = self.request("shared-name", ResourceAccessMode.EXCLUSIVE)
        one = self.acquire(first, resource)
        two = self.acquire(second, resource)
        self.assertNotEqual(one.lease.lease_id, two.lease.lease_id)
        self.assertEqual(one.lease.fencing_token, 1)
        self.assertEqual(two.lease.fencing_token, 1)


if __name__ == "__main__":
    unittest.main()
