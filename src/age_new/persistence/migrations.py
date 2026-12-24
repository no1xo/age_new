"""Immutable, checksummed SQLite schema migrations."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256


@dataclass(frozen=True, slots=True)
class Migration:
    version: int
    migration_id: str
    statements: tuple[str, ...]

    @property
    def checksum(self) -> str:
        material = "\n-- statement boundary --\n".join(self.statements)
        return sha256(material.encode("utf-8")).hexdigest()


MIGRATIONS = (
    Migration(
        version=1,
        migration_id="001_event_store_outbox",
        statements=(
            """
            CREATE TABLE events (
                event_id TEXT PRIMARY KEY,
                event_type TEXT NOT NULL CHECK (length(trim(event_type)) > 0),
                schema_version INTEGER NOT NULL CHECK (schema_version >= 1),
                occurred_at TEXT NOT NULL,
                sequence INTEGER NOT NULL CHECK (sequence >= 1),
                workspace_id TEXT,
                task_id TEXT,
                agent_id TEXT,
                tab_id TEXT,
                page_id TEXT,
                conversation_id TEXT,
                context_id TEXT,
                model_id TEXT,
                execution_session_id TEXT,
                parent_event_id TEXT,
                causation_id TEXT,
                payload_json TEXT,
                payload_ref TEXT,
                CHECK (
                    (payload_json IS NOT NULL AND payload_ref IS NULL)
                    OR (payload_json IS NULL AND payload_ref IS NOT NULL)
                ),
                FOREIGN KEY (parent_event_id) REFERENCES events(event_id)
            )
            """,
            "CREATE INDEX events_task_sequence_idx ON events(task_id, sequence, event_id)",
            "CREATE INDEX events_workspace_sequence_idx ON events(workspace_id, sequence, event_id)",
            "CREATE INDEX events_occurred_at_idx ON events(occurred_at)",
            """
            CREATE TRIGGER events_append_only_update
            BEFORE UPDATE ON events
            BEGIN
                SELECT RAISE(ABORT, 'event store is append-only');
            END
            """,
            """
            CREATE TRIGGER events_append_only_delete
            BEFORE DELETE ON events
            BEGIN
                SELECT RAISE(ABORT, 'event store is append-only');
            END
            """,
            """
            CREATE TABLE outbox (
                event_id TEXT NOT NULL,
                destination TEXT NOT NULL CHECK (length(trim(destination)) > 0),
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'delivered')),
                attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
                created_at TEXT NOT NULL,
                delivered_at TEXT,
                last_error TEXT,
                PRIMARY KEY (event_id, destination),
                FOREIGN KEY (event_id) REFERENCES events(event_id) ON DELETE RESTRICT,
                CHECK (
                    (status = 'pending' AND delivered_at IS NULL)
                    OR (status = 'delivered' AND delivered_at IS NOT NULL)
                )
            )
            """,
            "CREATE INDEX outbox_pending_idx ON outbox(status, created_at, event_id)",
        ),
    ),
    Migration(
        version=2,
        migration_id="002_durable_tasks",
        statements=(
            """
            CREATE TABLE tasks (
                task_id TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL,
                state TEXT NOT NULL CHECK (state IN (
                    'Created', 'Planned', 'Ready', 'Queued', 'Assigned', 'Running',
                    'WaitingExternal', 'WaitingUser', 'Blocked', 'Checkpointing',
                    'Recovering', 'Succeeded', 'Failed', 'Cancelled', 'TimedOut'
                )),
                workflow_id TEXT,
                parent_task_id TEXT,
                assigned_agent_id TEXT,
                attempt_id TEXT,
                execution_session_id TEXT,
                checkpoint_ref TEXT,
                contract_json TEXT NOT NULL,
                dependencies_json TEXT NOT NULL,
                verifications_json TEXT NOT NULL,
                side_effects_reconciled INTEGER NOT NULL
                    CHECK (side_effects_reconciled IN (0, 1)),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                version INTEGER NOT NULL CHECK (version >= 1)
            )
            """,
            "CREATE INDEX tasks_workspace_state_idx ON tasks(workspace_id, state)",
            "CREATE INDEX tasks_workflow_idx ON tasks(workflow_id)",
        ),
    ),
)
