import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from age_new.agent_runtime import AgentRuntime
from age_new.core_runtime import CoreRuntime, CoreRuntimeConfig
from age_new.persistence import SQLiteDatabase
from age_new.task_assignment import TaskAssignmentService
from age_new.task_leases import TaskLeaseManager
from age_new.task_supervisor import TaskSupervisor, TaskSupervisorTransport


class CoreRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.config = CoreRuntimeConfig(
            database_path=Path("/tmp/age-new.sqlite3"),
            tombstone_journal_path=Path("/tmp/age-new/tombstones.jsonl"),
            extension_id="a" * 32,
            pairing_token="b" * 48,
            workspace_id="workspace-test",
            browser_bridge_port=8766,
        )

    def test_configuration_parses_port_and_does_not_expose_pairing_secret(self):
        config = CoreRuntimeConfig.from_environment({
            "AGE_NEW_DB_PATH": "/tmp/db.sqlite3",
            "AGE_NEW_TOMBSTONE_JOURNAL_PATH": "/tmp/journal/tombstones.jsonl",
            "AGE_NEW_EXTENSION_ID": "a" * 32,
            "AGE_NEW_BROWSER_BRIDGE_TOKEN": "secret-token",
            "AGE_NEW_WORKSPACE_ID": "workspace",
            "AGE_NEW_BROWSER_BRIDGE_PORT": "18766",
        })
        self.assertEqual(config.browser_bridge_port, 18766)
        self.assertNotIn("secret-token", repr(config))

    def test_configuration_rejects_invalid_port(self):
        values = {
            "AGE_NEW_DB_PATH": "/tmp/db.sqlite3",
            "AGE_NEW_TOMBSTONE_JOURNAL_PATH": "/tmp/journal/tombstones.jsonl",
            "AGE_NEW_EXTENSION_ID": "a" * 32,
            "AGE_NEW_BROWSER_BRIDGE_TOKEN": "secret-token",
            "AGE_NEW_WORKSPACE_ID": "workspace",
            "AGE_NEW_BROWSER_BRIDGE_PORT": "not-a-port",
        }
        with self.assertRaisesRegex(SystemExit, "must be an integer"):
            CoreRuntimeConfig.from_environment(values)
        values["AGE_NEW_BROWSER_BRIDGE_PORT"] = "65536"
        with self.assertRaisesRegex(SystemExit, "between 0 and 65535"):
            CoreRuntimeConfig.from_environment(values)

    def test_startup_orders_journal_database_recovery_and_listener(self):
        events = []
        database = Mock()
        server = Mock()

        def journal_factory(path):
            events.append(("journal", path))
            return "journal"

        def database_factory(path, *, tombstone_journal):
            events.append(("database", path, tombstone_journal))
            return database

        def recovery(value):
            events.append(("recovery", value))
            self.assertIs(value, database)

        def server_factory(value, **kwargs):
            events.append(("server", value, kwargs))
            return server

        runtime = CoreRuntime(
            self.config,
            journal_factory=journal_factory,
            database_factory=database_factory,
            recovery=recovery,
            server_factory=server_factory,
        )
        self.assertEqual(runtime.health(), {"status": "stopped"})
        self.assertIs(runtime.start(), server)
        self.assertEqual(runtime.health(), {"status": "ready"})
        self.assertEqual([event[0] for event in events], [
            "journal", "database", "recovery", "server",
        ])
        database.initialize.assert_called_once()
        self.assertEqual(events[-1][2]["port"], 8766)
        self.assertEqual(events[-1][2]["workspace_id"].value, "workspace-test")
        self.assertEqual(events[-1][2]["health_provider"](), {"status": "ready"})
        runtime.close()
        self.assertEqual(runtime.health(), {"status": "stopped"})

    def test_runtime_composes_shared_agent_and_task_services_after_recovery(self):
        with TemporaryDirectory() as temporary:
            database = SQLiteDatabase(Path(temporary) / "runtime.sqlite3")
            server = Mock()
            observed = {}

            def server_factory(value, **kwargs):
                observed.update(kwargs)
                self.assertIs(value, database)
                return server

            runtime = CoreRuntime(
                self.config,
                journal_factory=lambda path: object(),
                database_factory=lambda path, **kwargs: database,
                recovery=lambda value: None,
                server_factory=server_factory,
            )
            with self.assertRaisesRegex(RuntimeError, "unavailable"):
                _ = runtime.services

            runtime.start()
            services = runtime.services
            self.assertIsInstance(services.agent_runtime, AgentRuntime)
            self.assertIsInstance(services.task_assignment, TaskAssignmentService)
            self.assertIsInstance(services.task_supervisor, TaskSupervisor)
            self.assertIsInstance(services.supervisor_transport, TaskSupervisorTransport)
            self.assertIs(services.agent_runtime.database, database)
            self.assertIs(services.task_assignment.database, database)
            self.assertIs(services.task_supervisor.database, database)
            self.assertIs(services.supervisor_transport.supervisor, services.task_supervisor)
            self.assertIsInstance(services.task_lease_manager, TaskLeaseManager)
            self.assertIs(services.task_lease_manager.database, database)
            self.assertIsNone(services.task_execution)
            self.assertIs(observed["runtime_services"], services)
            runtime.close()
            with self.assertRaisesRegex(RuntimeError, "unavailable"):
                _ = runtime.services

    def test_runtime_composes_explicit_task_execution_with_shared_executor_dependencies(self):
        with TemporaryDirectory() as temporary:
            database = SQLiteDatabase(Path(temporary) / "runtime.sqlite3")
            server = Mock()
            captured = {}

            class Executor:
                def __init__(self, db, task_leases):
                    self.database = db
                    self.task_lease_manager = task_leases
                    self.execute = Mock(return_value="executed")

            def executor_factory(db, task_leases):
                captured["database"] = db
                captured["task_leases"] = task_leases
                return Executor(db, task_leases)

            runtime = CoreRuntime(
                self.config,
                journal_factory=lambda path: object(),
                database_factory=lambda path, **kwargs: database,
                recovery=lambda value: None,
                server_factory=lambda value, **kwargs: server,
                tool_executor_factory=executor_factory,
            )
            runtime.start()
            services = runtime.services
            self.assertIs(captured["database"], database)
            self.assertIs(captured["task_leases"], services.task_lease_manager)
            self.assertIsNotNone(services.task_execution)
            self.assertIs(services.task_execution.database, database)
            self.assertIs(services.task_execution.task_lease_manager, services.task_lease_manager)
            runtime.close()
            with self.assertRaisesRegex(RuntimeError, "unavailable"):
                _ = runtime.services

    def test_invalid_tool_executor_composition_prevents_listener_construction(self):
        with TemporaryDirectory() as temporary:
            database = SQLiteDatabase(Path(temporary) / "runtime.sqlite3")
            server_factory = Mock()

            class WrongExecutor:
                database = object()
                task_lease_manager = object()

                def execute(self, *args, **kwargs):
                    return None

            runtime = CoreRuntime(
                self.config,
                journal_factory=lambda path: object(),
                database_factory=lambda path, **kwargs: database,
                recovery=lambda value: None,
                server_factory=server_factory,
                tool_executor_factory=lambda db, leases: WrongExecutor(),
            )
            with self.assertRaisesRegex(ValueError, "Core Runtime database"):
                runtime.start()
            self.assertEqual(runtime.health(), {"status": "failed"})
            server_factory.assert_not_called()

    def test_runtime_composition_failure_prevents_listener_construction(self):
        class DatabaseWithoutTransactions:
            def initialize(self):
                return None

        database = DatabaseWithoutTransactions()
        server_factory = Mock()
        runtime = CoreRuntime(
            self.config,
            journal_factory=lambda path: object(),
            database_factory=lambda path, **kwargs: database,
            recovery=lambda value: None,
            server_factory=server_factory,
        )
        with self.assertRaisesRegex(TypeError, "database must provide transaction"):
            runtime.start()
        self.assertEqual(runtime.health(), {"status": "failed"})
        server_factory.assert_not_called()

    def test_health_reports_starting_during_server_composition(self):
        server = Mock()

        def server_factory(database, **kwargs):
            self.assertEqual(kwargs["health_provider"](), {"status": "starting"})
            return server

        runtime = CoreRuntime(
            self.config,
            journal_factory=lambda path: object(),
            database_factory=lambda path, **kwargs: Mock(),
            recovery=lambda database: None,
            server_factory=server_factory,
        )
        runtime.start()
        self.assertEqual(runtime.health(), {"status": "ready"})
        runtime.close()
        self.assertEqual(runtime.health(), {"status": "stopped"})

    def test_recovery_failure_prevents_listener_construction(self):
        database = Mock()
        server_factory = Mock()
        runtime = CoreRuntime(
            self.config,
            journal_factory=lambda path: object(),
            database_factory=lambda path, **kwargs: database,
            recovery=Mock(side_effect=RuntimeError("recovery failed")),
            server_factory=server_factory,
        )
        with self.assertRaisesRegex(RuntimeError, "recovery failed"):
            runtime.start()
        self.assertEqual(runtime.health(), {"status": "failed"})
        database.initialize.assert_called_once()
        server_factory.assert_not_called()

    def test_serve_forever_closes_listener_after_interrupt(self):
        server = Mock()
        server.serve_forever.side_effect = KeyboardInterrupt
        runtime = CoreRuntime(
            self.config,
            journal_factory=lambda path: object(),
            database_factory=lambda path, **kwargs: Mock(),
            recovery=lambda database: None,
            server_factory=lambda database, **kwargs: server,
        )
        runtime.serve_forever()
        server.server_close.assert_called_once()
        runtime.close()
        server.server_close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
