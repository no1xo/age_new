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
    Migration(
        version=3,
        migration_id="003_checkpoints_and_operation_journal",
        statements=(
            """
            CREATE TABLE checkpoints (
                checkpoint_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                attempt_id TEXT NOT NULL,
                sequence INTEGER NOT NULL CHECK (sequence >= 1),
                created_at TEXT NOT NULL,
                state_json TEXT NOT NULL,
                artifact_refs_json TEXT NOT NULL,
                checksum TEXT NOT NULL CHECK (length(checksum) = 64),
                UNIQUE (task_id, sequence),
                FOREIGN KEY (task_id) REFERENCES tasks(task_id) ON DELETE RESTRICT
            )
            """,
            "CREATE INDEX checkpoints_task_sequence_idx ON checkpoints(task_id, sequence DESC)",
            """
            CREATE TRIGGER checkpoints_append_only_update
            BEFORE UPDATE ON checkpoints
            BEGIN
                SELECT RAISE(ABORT, 'checkpoints are append-only');
            END
            """,
            """
            CREATE TRIGGER checkpoints_append_only_delete
            BEFORE DELETE ON checkpoints
            BEGIN
                SELECT RAISE(ABORT, 'checkpoints are append-only');
            END
            """,
            """
            CREATE TABLE operations (
                operation_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                attempt_id TEXT NOT NULL,
                idempotency_key TEXT NOT NULL CHECK (length(trim(idempotency_key)) > 0),
                operation_type TEXT NOT NULL CHECK (length(trim(operation_type)) > 0),
                request_hash TEXT NOT NULL CHECK (length(request_hash) = 64),
                status TEXT NOT NULL CHECK (status IN (
                    'prepared', 'outcome_unknown', 'succeeded', 'failed', 'cancelled'
                )),
                result_ref TEXT,
                error_code TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE (task_id, idempotency_key),
                FOREIGN KEY (task_id) REFERENCES tasks(task_id) ON DELETE RESTRICT
            )
            """,
            "CREATE INDEX operations_task_status_idx ON operations(task_id, status, created_at)",
        ),
    ),
    Migration(
        version=4,
        migration_id="004_outbox_delivery_leases",
        statements=(
            "ALTER TABLE outbox ADD COLUMN lease_owner TEXT",
            "ALTER TABLE outbox ADD COLUMN lease_token TEXT",
            "ALTER TABLE outbox ADD COLUMN lease_until TEXT",
            "ALTER TABLE outbox ADD COLUMN next_attempt_at TEXT",
            "CREATE INDEX outbox_claim_idx ON outbox(status, next_attempt_at, lease_until, created_at)",
        ),
    ),
    Migration(
        version=5,
        migration_id="005_causal_recovery_ordering",
        statements=(
            "ALTER TABLE checkpoints ADD COLUMN event_sequence INTEGER CHECK (event_sequence IS NULL OR event_sequence >= 1)",
            "ALTER TABLE operations ADD COLUMN last_event_sequence INTEGER CHECK (last_event_sequence IS NULL OR last_event_sequence >= 1)",
            "CREATE UNIQUE INDEX events_task_sequence_unique_idx ON events(task_id, sequence) WHERE task_id IS NOT NULL",
        ),
    ),
    Migration(
        version=6,
        migration_id="006_context_graph_storage",
        statements=(
            """
            CREATE TABLE graph_nodes (
                node_id TEXT PRIMARY KEY,
                node_type TEXT NOT NULL,
                schema_version INTEGER NOT NULL CHECK (schema_version >= 1),
                canonical_ref TEXT NOT NULL CHECK (length(trim(canonical_ref)) > 0),
                scope_type TEXT NOT NULL CHECK (scope_type IN ('agent_local', 'task', 'workspace', 'global')),
                scope_id TEXT,
                created_at TEXT NOT NULL,
                observed_at TEXT NOT NULL,
                valid_from TEXT,
                valid_until TEXT,
                lifecycle_state TEXT NOT NULL CHECK (lifecycle_state IN ('active', 'superseded', 'retracted', 'tombstoned')),
                CHECK ((scope_type = 'global' AND scope_id IS NULL) OR (scope_type <> 'global' AND scope_id IS NOT NULL)),
                CHECK (valid_from IS NULL OR valid_until IS NULL OR valid_until >= valid_from)
            )
            """,
            "CREATE INDEX graph_nodes_scope_idx ON graph_nodes(scope_type, scope_id, lifecycle_state, node_id)",
            """
            CREATE TABLE graph_edges (
                edge_id TEXT PRIMARY KEY,
                edge_type TEXT NOT NULL,
                from_node TEXT NOT NULL,
                to_node TEXT NOT NULL,
                scope_type TEXT NOT NULL CHECK (scope_type IN ('agent_local', 'task', 'workspace', 'global')),
                scope_id TEXT,
                schema_version INTEGER NOT NULL CHECK (schema_version >= 1),
                observed_at TEXT NOT NULL,
                source_ref TEXT NOT NULL CHECK (length(trim(source_ref)) > 0),
                evidence_grade TEXT NOT NULL CHECK (length(trim(evidence_grade)) > 0),
                valid_from TEXT,
                valid_until TEXT,
                supersedes_edge_id TEXT,
                lifecycle_state TEXT NOT NULL CHECK (lifecycle_state IN ('active', 'superseded', 'retracted', 'tombstoned')),
                CHECK ((scope_type = 'global' AND scope_id IS NULL) OR (scope_type <> 'global' AND scope_id IS NOT NULL)),
                CHECK (valid_from IS NULL OR valid_until IS NULL OR valid_until >= valid_from),
                FOREIGN KEY (from_node) REFERENCES graph_nodes(node_id) ON DELETE RESTRICT,
                FOREIGN KEY (to_node) REFERENCES graph_nodes(node_id) ON DELETE RESTRICT,
                FOREIGN KEY (supersedes_edge_id) REFERENCES graph_edges(edge_id) ON DELETE RESTRICT
            )
            """,
            "CREATE INDEX graph_edges_from_idx ON graph_edges(from_node, lifecycle_state, edge_id)",
            "CREATE INDEX graph_edges_to_idx ON graph_edges(to_node, lifecycle_state, edge_id)",
            "CREATE INDEX graph_edges_scope_idx ON graph_edges(scope_type, scope_id, lifecycle_state, edge_id)",
            """
            CREATE TRIGGER graph_nodes_append_only_update
            BEFORE UPDATE ON graph_nodes
            BEGIN SELECT RAISE(ABORT, 'graph nodes are append-only'); END
            """,
            """
            CREATE TRIGGER graph_nodes_append_only_delete
            BEFORE DELETE ON graph_nodes
            BEGIN SELECT RAISE(ABORT, 'graph nodes are append-only'); END
            """,
            """
            CREATE TRIGGER graph_edges_append_only_update
            BEFORE UPDATE ON graph_edges
            BEGIN SELECT RAISE(ABORT, 'graph edges are append-only'); END
            """,
            """
            CREATE TRIGGER graph_edges_append_only_delete
            BEFORE DELETE ON graph_edges
            BEGIN SELECT RAISE(ABORT, 'graph edges are append-only'); END
            """,
        ),
    ),
    Migration(
        version=7,
        migration_id="007_graph_projection_receipts",
        statements=(
            """
            CREATE TABLE graph_projection_receipts (
                event_id TEXT NOT NULL,
                projection_name TEXT NOT NULL CHECK (length(trim(projection_name)) BETWEEN 1 AND 128),
                projection_version INTEGER NOT NULL CHECK (projection_version >= 1),
                content_hash TEXT NOT NULL CHECK (length(content_hash) = 64),
                projected_at TEXT NOT NULL,
                PRIMARY KEY (event_id, projection_name, projection_version),
                FOREIGN KEY (event_id) REFERENCES events(event_id) ON DELETE RESTRICT
            )
            """,
            "CREATE INDEX graph_projection_name_idx ON graph_projection_receipts(projection_name, projection_version, event_id)",
            """
            CREATE TRIGGER graph_projection_receipts_append_only_update
            BEFORE UPDATE ON graph_projection_receipts
            BEGIN SELECT RAISE(ABORT, 'graph projection receipts are append-only'); END
            """,
            """
            CREATE TRIGGER graph_projection_receipts_append_only_delete
            BEFORE DELETE ON graph_projection_receipts
            BEGIN SELECT RAISE(ABORT, 'graph projection receipts are append-only'); END
            """,
        ),
    ),
    Migration(
        version=8,
        migration_id="008_scoped_memory_records",
        statements=(
            """
            CREATE TABLE memory_records (
                memory_id TEXT NOT NULL,
                record_version INTEGER NOT NULL CHECK (record_version >= 1),
                record_type TEXT NOT NULL CHECK (record_type IN (
                    'observed_fact', 'user_instruction', 'user_preference', 'decision',
                    'hypothesis', 'inference', 'summary'
                )),
                scope_type TEXT NOT NULL CHECK (scope_type IN ('agent_local', 'task', 'workspace', 'global')),
                scope_id TEXT,
                subject TEXT NOT NULL CHECK (length(trim(subject)) > 0),
                predicate TEXT NOT NULL CHECK (length(trim(predicate)) > 0),
                claim TEXT NOT NULL CHECK (length(trim(claim)) > 0),
                evidence_grade TEXT NOT NULL CHECK (length(trim(evidence_grade)) > 0),
                created_at TEXT NOT NULL,
                observed_at TEXT NOT NULL,
                created_by TEXT NOT NULL CHECK (length(trim(created_by)) > 0),
                idempotency_key TEXT NOT NULL CHECK (length(trim(idempotency_key)) BETWEEN 1 AND 256),
                status TEXT NOT NULL CHECK (status IN ('active', 'conflicted', 'superseded', 'retracted', 'tombstoned')),
                valid_from TEXT,
                valid_until TEXT,
                supersedes_memory_id TEXT,
                supersedes_record_version INTEGER,
                retracts_memory_id TEXT,
                retracts_record_version INTEGER,
                PRIMARY KEY (memory_id, record_version),
                CHECK ((scope_type = 'global' AND scope_id IS NULL) OR (scope_type <> 'global' AND scope_id IS NOT NULL)),
                CHECK (valid_from IS NULL OR valid_until IS NULL OR valid_until >= valid_from),
                CHECK ((supersedes_memory_id IS NULL AND supersedes_record_version IS NULL) OR (supersedes_memory_id IS NOT NULL AND supersedes_record_version IS NOT NULL AND supersedes_record_version >= 1)),
                CHECK ((retracts_memory_id IS NULL AND retracts_record_version IS NULL) OR (retracts_memory_id IS NOT NULL AND retracts_record_version IS NOT NULL AND retracts_record_version >= 1)),
                FOREIGN KEY (supersedes_memory_id, supersedes_record_version) REFERENCES memory_records(memory_id, record_version) ON DELETE RESTRICT,
                FOREIGN KEY (retracts_memory_id, retracts_record_version) REFERENCES memory_records(memory_id, record_version) ON DELETE RESTRICT
            )
            """,
            "CREATE INDEX memory_records_scope_idx ON memory_records(scope_type, scope_id, memory_id, record_version DESC)",
            "CREATE UNIQUE INDEX memory_records_idempotency_idx ON memory_records(scope_type, COALESCE(scope_id, ''), idempotency_key)",
            """
            CREATE TABLE memory_evidence_refs (
                memory_id TEXT NOT NULL,
                record_version INTEGER NOT NULL,
                evidence_id TEXT NOT NULL,
                source_ref TEXT NOT NULL CHECK (length(trim(source_ref)) > 0),
                evidence_grade TEXT NOT NULL CHECK (length(trim(evidence_grade)) > 0),
                observed_at TEXT NOT NULL,
                valid_from TEXT,
                valid_until TEXT,
                PRIMARY KEY (memory_id, record_version, evidence_id),
                CHECK (valid_from IS NULL OR valid_until IS NULL OR valid_until >= valid_from),
                FOREIGN KEY (memory_id, record_version) REFERENCES memory_records(memory_id, record_version) ON DELETE RESTRICT
            )
            """,
            "CREATE INDEX memory_evidence_source_idx ON memory_evidence_refs(source_ref)",
            """
            CREATE TRIGGER memory_records_append_only_update
            BEFORE UPDATE ON memory_records
            BEGIN SELECT RAISE(ABORT, 'memory records are append-only'); END
            """,
            """
            CREATE TRIGGER memory_records_append_only_delete
            BEFORE DELETE ON memory_records
            BEGIN SELECT RAISE(ABORT, 'memory records are append-only'); END
            """,
            """
            CREATE TRIGGER memory_evidence_refs_append_only_update
            BEFORE UPDATE ON memory_evidence_refs
            BEGIN SELECT RAISE(ABORT, 'memory evidence references are append-only'); END
            """,
            """
            CREATE TRIGGER memory_evidence_refs_append_only_delete
            BEFORE DELETE ON memory_evidence_refs
            BEGIN SELECT RAISE(ABORT, 'memory evidence references are append-only'); END
            """,
        ),
    ),

    Migration(
        version=9,
        migration_id="009_durable_agent_lifecycle",
        statements=(
            """
            CREATE TABLE agents (
                agent_id TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL,
                tab_id TEXT NOT NULL,
                conversation_id TEXT NOT NULL,
                state TEXT NOT NULL CHECK (state IN (
                    'dormant', 'active', 'blocked', 'suspended', 'terminated'
                )),
                capability_refs_json TEXT NOT NULL,
                is_primary INTEGER NOT NULL CHECK (is_primary IN (0, 1)),
                parent_agent_id TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                version INTEGER NOT NULL CHECK (version >= 1),
                CHECK (
                    (is_primary = 1 AND parent_agent_id IS NULL)
                    OR (is_primary = 0 AND parent_agent_id IS NOT NULL)
                ),
                FOREIGN KEY (parent_agent_id) REFERENCES agents(agent_id) ON DELETE RESTRICT
            )
            """,
            "CREATE UNIQUE INDEX agents_primary_conversation_idx ON agents(workspace_id, conversation_id) WHERE is_primary = 1 AND state <> 'terminated'",
            "CREATE INDEX agents_conversation_idx ON agents(workspace_id, tab_id, conversation_id, state)",
            "CREATE INDEX agents_parent_idx ON agents(parent_agent_id, state)",
        ),
    ),

    Migration(
        version=10,
        migration_id="010_fenced_task_leases",
        statements=(
            """
            CREATE TABLE task_leases (
                lease_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                agent_id TEXT NOT NULL,
                attempt_id TEXT NOT NULL,
                execution_session_id TEXT NOT NULL,
                fencing_token INTEGER NOT NULL CHECK (fencing_token >= 1),
                status TEXT NOT NULL CHECK (status IN ('active', 'released', 'expired', 'revoked')),
                issued_at TEXT NOT NULL,
                heartbeat_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                closed_at TEXT,
                version INTEGER NOT NULL CHECK (version >= 1),
                CHECK (heartbeat_at >= issued_at),
                CHECK (expires_at > heartbeat_at),
                CHECK (
                    (status = 'active' AND closed_at IS NULL)
                    OR (status <> 'active' AND closed_at IS NOT NULL)
                ),
                FOREIGN KEY (task_id) REFERENCES tasks(task_id) ON DELETE RESTRICT,
                FOREIGN KEY (agent_id) REFERENCES agents(agent_id) ON DELETE RESTRICT
            )
            """,
            "CREATE UNIQUE INDEX task_leases_fencing_token_idx ON task_leases(task_id, fencing_token)",
            "CREATE UNIQUE INDEX task_leases_one_active_idx ON task_leases(task_id) WHERE status = 'active'",
            "CREATE INDEX task_leases_history_idx ON task_leases(task_id, fencing_token DESC)",
        ),
    ),

    Migration(
        version=11,
        migration_id="011_supervisor_event_inbox",
        statements=(
            """
            CREATE TABLE supervisor_inbox (
                event_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                event_sequence INTEGER NOT NULL CHECK (event_sequence >= 1),
                observed_task_version INTEGER NOT NULL CHECK (observed_task_version >= 1),
                task_state TEXT NOT NULL,
                action TEXT NOT NULL,
                reason TEXT NOT NULL,
                ready_task_ids_json TEXT NOT NULL,
                processed_at TEXT NOT NULL,
                FOREIGN KEY (event_id) REFERENCES events(event_id) ON DELETE RESTRICT,
                FOREIGN KEY (task_id) REFERENCES tasks(task_id) ON DELETE RESTRICT
            )
            """,
            "CREATE INDEX supervisor_inbox_task_idx ON supervisor_inbox(task_id, event_sequence)",
        ),
    ),

    Migration(
        version=12,
        migration_id="012_shared_exclusive_resource_leases",
        statements=(
            """
            CREATE TABLE resource_leases (
                lease_id TEXT PRIMARY KEY,
                resource_id TEXT NOT NULL,
                resource_kind TEXT NOT NULL CHECK (
                    resource_kind IN (
                        'file', 'worktree', 'terminal', 'browser_tab',
                        'notebook_kernel', 'execution_session', 'other'
                    )
                ),
                workspace_id TEXT NOT NULL,
                task_id TEXT NOT NULL,
                agent_id TEXT NOT NULL,
                attempt_id TEXT NOT NULL,
                execution_session_id TEXT NOT NULL,
                access_mode TEXT NOT NULL CHECK (access_mode IN ('shared_read', 'exclusive')),
                fencing_token INTEGER NOT NULL CHECK (fencing_token >= 1),
                status TEXT NOT NULL CHECK (status IN ('active', 'released', 'expired', 'revoked')),
                issued_at TEXT NOT NULL,
                heartbeat_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                closed_at TEXT,
                version INTEGER NOT NULL CHECK (version >= 1),
                CHECK (heartbeat_at >= issued_at),
                CHECK (expires_at > heartbeat_at),
                CHECK (
                    (status = 'active' AND closed_at IS NULL)
                    OR (status <> 'active' AND closed_at IS NOT NULL)
                ),
                UNIQUE (workspace_id, resource_id, fencing_token),
                FOREIGN KEY (task_id) REFERENCES tasks(task_id) ON DELETE RESTRICT,
                FOREIGN KEY (agent_id) REFERENCES agents(agent_id) ON DELETE RESTRICT
            )
            """,
            "CREATE INDEX resource_leases_active_lookup_idx ON resource_leases(workspace_id, resource_id, status, access_mode)",
            "CREATE INDEX resource_leases_owner_idx ON resource_leases(task_id, attempt_id, execution_session_id)",
            """
            CREATE TRIGGER resource_lease_conflict_insert
            BEFORE INSERT ON resource_leases
            WHEN NEW.status = 'active' AND EXISTS (
                SELECT 1 FROM resource_leases existing
                WHERE existing.workspace_id = NEW.workspace_id
                  AND existing.resource_id = NEW.resource_id
                  AND existing.status = 'active'
                  AND (NEW.access_mode = 'exclusive' OR existing.access_mode = 'exclusive')
            )
            BEGIN
                SELECT RAISE(ABORT, 'resource lease conflict');
            END
            """,
            """
            CREATE TRIGGER resource_lease_conflict_update
            BEFORE UPDATE OF workspace_id, resource_id, access_mode, status ON resource_leases
            WHEN NEW.status = 'active' AND EXISTS (
                SELECT 1 FROM resource_leases existing
                WHERE existing.workspace_id = NEW.workspace_id
                  AND existing.resource_id = NEW.resource_id
                  AND existing.status = 'active'
                  AND existing.lease_id <> NEW.lease_id
                  AND (NEW.access_mode = 'exclusive' OR existing.access_mode = 'exclusive')
            )
            BEGIN
                SELECT RAISE(ABORT, 'resource lease conflict');
            END
            """,
        ),
    ),

    Migration(
        version=13,
        migration_id="013_context_graph_projection_generations",
        statements=(
            """
            CREATE TABLE graph_projection_generations (
                generation_id TEXT PRIMARY KEY,
                state TEXT NOT NULL CHECK (state IN ('building', 'active', 'retired')),
                projection_name TEXT NOT NULL CHECK (length(trim(projection_name)) BETWEEN 1 AND 128),
                builder_version INTEGER NOT NULL CHECK (builder_version >= 1),
                started_at TEXT NOT NULL,
                activated_at TEXT,
                source_event_count INTEGER NOT NULL CHECK (source_event_count >= 0),
                source_high_watermark INTEGER NOT NULL DEFAULT 0 CHECK (source_high_watermark >= 0),
                content_hash TEXT,
                CHECK (
                    (state = 'active' AND activated_at IS NOT NULL)
                    OR (state <> 'active')
                )
            )
            """,
            "CREATE UNIQUE INDEX graph_projection_one_active_generation_idx ON graph_projection_generations(state) WHERE state = 'active'",
            "CREATE UNIQUE INDEX graph_projection_one_building_per_name_idx ON graph_projection_generations(projection_name) WHERE state = 'building'",
            """
            CREATE TABLE graph_projection_active (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                generation_id TEXT NOT NULL,
                FOREIGN KEY (generation_id) REFERENCES graph_projection_generations(generation_id) ON DELETE RESTRICT
            )
            """,
            """
            CREATE TABLE graph_generation_nodes (
                generation_id TEXT NOT NULL,
                node_id TEXT NOT NULL,
                node_type TEXT NOT NULL,
                schema_version INTEGER NOT NULL CHECK (schema_version >= 1),
                canonical_ref TEXT NOT NULL CHECK (length(trim(canonical_ref)) > 0),
                scope_type TEXT NOT NULL CHECK (scope_type IN ('agent_local', 'task', 'workspace', 'global')),
                scope_id TEXT,
                created_at TEXT NOT NULL,
                observed_at TEXT NOT NULL,
                valid_from TEXT,
                valid_until TEXT,
                lifecycle_state TEXT NOT NULL CHECK (lifecycle_state IN ('active', 'superseded', 'retracted', 'tombstoned')),
                PRIMARY KEY (generation_id, node_id),
                CHECK ((scope_type = 'global' AND scope_id IS NULL) OR (scope_type <> 'global' AND scope_id IS NOT NULL)),
                CHECK (valid_from IS NULL OR valid_until IS NULL OR valid_until >= valid_from),
                FOREIGN KEY (generation_id) REFERENCES graph_projection_generations(generation_id) ON DELETE RESTRICT
            )
            """,
            "CREATE INDEX graph_generation_nodes_scope_idx ON graph_generation_nodes(generation_id, scope_type, scope_id, lifecycle_state, node_id)",
            """
            CREATE TABLE graph_generation_edges (
                generation_id TEXT NOT NULL,
                edge_id TEXT NOT NULL,
                edge_type TEXT NOT NULL,
                from_node TEXT NOT NULL,
                to_node TEXT NOT NULL,
                scope_type TEXT NOT NULL CHECK (scope_type IN ('agent_local', 'task', 'workspace', 'global')),
                scope_id TEXT,
                schema_version INTEGER NOT NULL CHECK (schema_version >= 1),
                observed_at TEXT NOT NULL,
                source_ref TEXT NOT NULL CHECK (length(trim(source_ref)) > 0),
                evidence_grade TEXT NOT NULL CHECK (length(trim(evidence_grade)) > 0),
                valid_from TEXT,
                valid_until TEXT,
                supersedes_edge_id TEXT,
                lifecycle_state TEXT NOT NULL CHECK (lifecycle_state IN ('active', 'superseded', 'retracted', 'tombstoned')),
                PRIMARY KEY (generation_id, edge_id),
                CHECK ((scope_type = 'global' AND scope_id IS NULL) OR (scope_type <> 'global' AND scope_id IS NOT NULL)),
                CHECK (valid_from IS NULL OR valid_until IS NULL OR valid_until >= valid_from),
                FOREIGN KEY (generation_id, from_node) REFERENCES graph_generation_nodes(generation_id, node_id) ON DELETE RESTRICT,
                FOREIGN KEY (generation_id, to_node) REFERENCES graph_generation_nodes(generation_id, node_id) ON DELETE RESTRICT,
                FOREIGN KEY (generation_id, supersedes_edge_id) REFERENCES graph_generation_edges(generation_id, edge_id) ON DELETE RESTRICT
            )
            """,
            "CREATE INDEX graph_generation_edges_from_idx ON graph_generation_edges(generation_id, from_node, lifecycle_state, edge_id)",
            "CREATE INDEX graph_generation_edges_to_idx ON graph_generation_edges(generation_id, to_node, lifecycle_state, edge_id)",
            """
            CREATE TABLE graph_generation_receipts (
                generation_id TEXT NOT NULL,
                event_id TEXT NOT NULL,
                projection_name TEXT NOT NULL CHECK (length(trim(projection_name)) BETWEEN 1 AND 128),
                projection_version INTEGER NOT NULL CHECK (projection_version >= 1),
                content_hash TEXT NOT NULL CHECK (length(content_hash) = 64),
                projected_at TEXT NOT NULL,
                PRIMARY KEY (generation_id, event_id, projection_name, projection_version),
                FOREIGN KEY (generation_id) REFERENCES graph_projection_generations(generation_id) ON DELETE RESTRICT,
                FOREIGN KEY (event_id) REFERENCES events(event_id) ON DELETE RESTRICT
            )
            """,
            "CREATE INDEX graph_generation_receipts_event_idx ON graph_generation_receipts(generation_id, event_id)",
            """
            CREATE TABLE graph_generation_event_receipts (
                generation_id TEXT NOT NULL,
                event_id TEXT NOT NULL,
                projection_hash TEXT NOT NULL CHECK (length(projection_hash) = 64),
                processed_at TEXT NOT NULL,
                PRIMARY KEY (generation_id, event_id),
                FOREIGN KEY (generation_id) REFERENCES graph_projection_generations(generation_id) ON DELETE RESTRICT,
                FOREIGN KEY (event_id) REFERENCES events(event_id) ON DELETE RESTRICT
            )
            """,
            """
            CREATE TRIGGER graph_generation_event_receipts_append_only_update
            BEFORE UPDATE ON graph_generation_event_receipts
            BEGIN SELECT RAISE(ABORT, 'graph generation event receipts are append-only'); END
            """,
            """
            CREATE TRIGGER graph_generation_event_receipts_append_only_delete
            BEFORE DELETE ON graph_generation_event_receipts
            BEGIN SELECT RAISE(ABORT, 'graph generation event receipts are append-only'); END
            """,
            "INSERT INTO graph_projection_generations (generation_id, state, projection_name, builder_version, started_at, activated_at, source_event_count, source_high_watermark) VALUES ('legacy-v1', 'active', 'context-graph', 1, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), (SELECT COUNT(*) FROM events), COALESCE((SELECT MAX(rowid) FROM events), 0))",
            "INSERT INTO graph_projection_active (singleton, generation_id) VALUES (1, 'legacy-v1')",
            """
            INSERT INTO graph_generation_nodes (
                generation_id, node_id, node_type, schema_version, canonical_ref,
                scope_type, scope_id, created_at, observed_at, valid_from,
                valid_until, lifecycle_state
            )
            SELECT 'legacy-v1', node_id, node_type, schema_version, canonical_ref,
                   scope_type, scope_id, created_at, observed_at, valid_from,
                   valid_until, lifecycle_state
            FROM graph_nodes
            """,
            """
            INSERT INTO graph_generation_edges (
                generation_id, edge_id, edge_type, from_node, to_node, scope_type,
                scope_id, schema_version, observed_at, source_ref, evidence_grade,
                valid_from, valid_until, supersedes_edge_id, lifecycle_state
            )
            SELECT 'legacy-v1', edge_id, edge_type, from_node, to_node, scope_type,
                   scope_id, schema_version, observed_at, source_ref, evidence_grade,
                   valid_from, valid_until, supersedes_edge_id, lifecycle_state
            FROM graph_edges
            """,
            """
            INSERT INTO graph_generation_receipts (
                generation_id, event_id, projection_name, projection_version,
                content_hash, projected_at
            )
            SELECT 'legacy-v1', event_id, projection_name, projection_version,
                   content_hash, projected_at
            FROM graph_projection_receipts
            """,
            """
            CREATE TRIGGER graph_generation_nodes_append_only_update
            BEFORE UPDATE ON graph_generation_nodes
            BEGIN SELECT RAISE(ABORT, 'graph generation nodes are append-only'); END
            """,
            """
            CREATE TRIGGER graph_generation_nodes_append_only_delete
            BEFORE DELETE ON graph_generation_nodes
            BEGIN SELECT RAISE(ABORT, 'graph generation nodes are append-only'); END
            """,
            """
            CREATE TRIGGER graph_generation_edges_append_only_update
            BEFORE UPDATE ON graph_generation_edges
            BEGIN SELECT RAISE(ABORT, 'graph generation edges are append-only'); END
            """,
            """
            CREATE TRIGGER graph_generation_edges_append_only_delete
            BEFORE DELETE ON graph_generation_edges
            BEGIN SELECT RAISE(ABORT, 'graph generation edges are append-only'); END
            """,
            """
            CREATE TRIGGER graph_generation_receipts_append_only_update
            BEFORE UPDATE ON graph_generation_receipts
            BEGIN SELECT RAISE(ABORT, 'graph generation receipts are append-only'); END
            """,
            """
            CREATE TRIGGER graph_generation_receipts_append_only_delete
            BEFORE DELETE ON graph_generation_receipts
            BEGIN SELECT RAISE(ABORT, 'graph generation receipts are append-only'); END
            """,
        ),
    ),

    Migration(
        version=14,
        migration_id="014_artifact_catalog_references",
        statements=(
            """
            CREATE TABLE artifact_objects (
                sha256 TEXT PRIMARY KEY
                    CHECK (
                        length(sha256) = 64
                        AND sha256 = lower(sha256)
                        AND sha256 NOT GLOB '*[^0-9a-f]*'
                    ),
                byte_size INTEGER NOT NULL CHECK (byte_size >= 0),
                media_type TEXT NOT NULL
                    CHECK (length(trim(media_type)) BETWEEN 1 AND 255),
                created_at TEXT NOT NULL,
                retention_class TEXT NOT NULL
                    CHECK (
                        length(trim(retention_class)) BETWEEN 1 AND 64
                        AND substr(retention_class, 1, 1) GLOB '[A-Za-z0-9]'
                        AND retention_class NOT GLOB '*[^A-Za-z0-9_.:-]*'
                    ),
                state TEXT NOT NULL DEFAULT 'available'
                    CHECK (state IN ('available', 'purge_pending', 'purged'))
            )
            """,
            """
            CREATE TABLE artifact_references (
                reference_id TEXT PRIMARY KEY,
                sha256 TEXT NOT NULL,
                owner_type TEXT NOT NULL CHECK (owner_type IN (
                    'checkpoint', 'event', 'evidence', 'execution_session',
                    'media_asset', 'memory', 'observation', 'operation',
                    'task', 'tool_invocation'
                )),
                owner_id TEXT NOT NULL CHECK (
                    length(trim(owner_id)) BETWEEN 1 AND 128
                    AND substr(owner_id, 1, 1) GLOB '[A-Za-z0-9]'
                    AND owner_id NOT GLOB '*[^A-Za-z0-9._:-]*'
                ),
                purpose TEXT NOT NULL CHECK (purpose IN (
                    'checkpoint_payload', 'event_payload', 'evidence_source',
                    'execution_output', 'media_asset', 'memory_evidence',
                    'observation_payload', 'operation_result', 'task_result',
                    'tool_result'
                )),
                scope_type TEXT NOT NULL CHECK (scope_type IN (
                    'agent_local', 'task', 'workspace', 'global'
                )),
                scope_id TEXT,
                created_at TEXT NOT NULL,
                revoked_at TEXT,
                CHECK (
                    (scope_type = 'global' AND scope_id IS NULL)
                    OR (
                        scope_type <> 'global' AND scope_id IS NOT NULL
                        AND length(trim(scope_id)) BETWEEN 1 AND 128
                        AND substr(scope_id, 1, 1) GLOB '[A-Za-z0-9]'
                        AND scope_id NOT GLOB '*[^A-Za-z0-9._:-]*'
                    )
                ),
                FOREIGN KEY (sha256) REFERENCES artifact_objects(sha256) ON DELETE RESTRICT
            )
            """,
            "CREATE UNIQUE INDEX artifact_references_active_owner_idx ON artifact_references(owner_type, owner_id, purpose, sha256) WHERE revoked_at IS NULL",
            "CREATE INDEX artifact_references_active_object_idx ON artifact_references(sha256, revoked_at, reference_id)",
            "CREATE INDEX artifact_references_owner_idx ON artifact_references(owner_type, owner_id, revoked_at)",
            """
            CREATE TRIGGER artifact_objects_immutable_metadata
            BEFORE UPDATE ON artifact_objects
            WHEN OLD.sha256 <> NEW.sha256
              OR OLD.byte_size <> NEW.byte_size
              OR OLD.media_type <> NEW.media_type
              OR OLD.created_at <> NEW.created_at
              OR OLD.retention_class <> NEW.retention_class
              OR NOT (
                  OLD.state = NEW.state
                  OR (OLD.state = 'available' AND NEW.state = 'purge_pending')
                  OR (OLD.state = 'purge_pending' AND NEW.state = 'purged')
                  OR (OLD.state = 'purged' AND NEW.state = 'available')
              )
            BEGIN
                SELECT RAISE(ABORT, 'artifact object metadata is immutable or state transition is invalid');
            END
            """,
            """
            CREATE TRIGGER artifact_objects_purge_requires_no_active_references
            BEFORE UPDATE OF state ON artifact_objects
            WHEN NEW.state = 'purge_pending' AND EXISTS (
                SELECT 1 FROM artifact_references
                WHERE sha256 = OLD.sha256 AND revoked_at IS NULL
            )
            BEGIN
                SELECT RAISE(ABORT, 'artifact with active references cannot enter purge_pending');
            END
            """,
            """
            CREATE TRIGGER artifact_objects_no_delete
            BEFORE DELETE ON artifact_objects
            BEGIN
                SELECT RAISE(ABORT, 'artifact object catalog rows are retained');
            END
            """,
            """
            CREATE TRIGGER artifact_references_require_available_object
            BEFORE INSERT ON artifact_references
            WHEN NOT EXISTS (
                SELECT 1 FROM artifact_objects
                WHERE sha256 = NEW.sha256 AND state = 'available'
            )
            BEGIN
                SELECT RAISE(ABORT, 'artifact reference requires an available object');
            END
            """,
            """
            CREATE TRIGGER artifact_references_revoke_only
            BEFORE UPDATE ON artifact_references
            WHEN OLD.reference_id <> NEW.reference_id
              OR OLD.sha256 <> NEW.sha256
              OR OLD.owner_type <> NEW.owner_type
              OR OLD.owner_id <> NEW.owner_id
              OR OLD.purpose <> NEW.purpose
              OR OLD.scope_type <> NEW.scope_type
              OR OLD.scope_id IS NOT NEW.scope_id
              OR OLD.created_at <> NEW.created_at
              OR OLD.revoked_at IS NOT NULL
              OR NEW.revoked_at IS NULL
              OR length(trim(NEW.revoked_at)) = 0
            BEGIN
                SELECT RAISE(ABORT, 'artifact references are immutable except one-way revocation');
            END
            """,
            """
            CREATE TRIGGER artifact_references_no_delete
            BEFORE DELETE ON artifact_references
            BEGIN
                SELECT RAISE(ABORT, 'artifact reference rows are retained');
            END
            """,
        ),
    ),

    Migration(
        version=15,
        migration_id="015_artifact_backup_pins",
        statements=(
            """
            CREATE TABLE artifact_backup_sets (
                snapshot_id TEXT PRIMARY KEY,
                state TEXT NOT NULL CHECK (state IN ('building', 'complete', 'aborted', 'retired')),
                created_at TEXT NOT NULL,
                completed_at TEXT,
                CHECK (
                    (state = 'building' AND completed_at IS NULL)
                    OR (state = 'complete' AND completed_at IS NOT NULL)
                    OR (state IN ('aborted', 'retired'))
                )
            )
            """,
            """
            CREATE TABLE artifact_backup_pins (
                snapshot_id TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                pinned_at TEXT NOT NULL,
                PRIMARY KEY (snapshot_id, sha256),
                FOREIGN KEY (snapshot_id) REFERENCES artifact_backup_sets(snapshot_id) ON DELETE RESTRICT,
                FOREIGN KEY (sha256) REFERENCES artifact_objects(sha256) ON DELETE RESTRICT
            )
            """,
            "CREATE INDEX artifact_backup_pins_object_idx ON artifact_backup_pins(sha256, snapshot_id)",
            """
            CREATE TRIGGER artifact_backup_sets_state_transition
            BEFORE UPDATE ON artifact_backup_sets
            WHEN OLD.snapshot_id <> NEW.snapshot_id
              OR OLD.created_at <> NEW.created_at
              OR NOT (
                  OLD.state = NEW.state
                  OR (OLD.state = 'building' AND NEW.state IN ('complete', 'aborted'))
                  OR (OLD.state = 'complete' AND NEW.state = 'retired')
              )
            BEGIN
                SELECT RAISE(ABORT, 'artifact backup set state transition is invalid');
            END
            """,
            """
            CREATE TRIGGER artifact_backup_sets_no_delete
            BEFORE DELETE ON artifact_backup_sets
            BEGIN
                SELECT RAISE(ABORT, 'artifact backup set history is retained');
            END
            """,
            """
            CREATE TRIGGER artifact_backup_pins_no_update
            BEFORE UPDATE ON artifact_backup_pins
            BEGIN
                SELECT RAISE(ABORT, 'artifact backup pins are immutable');
            END
            """,
            """
            CREATE TRIGGER artifact_backup_pins_no_delete
            BEFORE DELETE ON artifact_backup_pins
            BEGIN
                SELECT RAISE(ABORT, 'artifact backup pins are retained');
            END
            """,
            """
            CREATE TRIGGER artifact_backup_pins_require_available_object
            BEFORE INSERT ON artifact_backup_pins
            WHEN NOT EXISTS (
                SELECT 1 FROM artifact_objects
                WHERE sha256 = NEW.sha256 AND state = 'available'
            )
            BEGIN
                SELECT RAISE(ABORT, 'backup pin requires an available artifact object');
            END
            """,
            """
            CREATE TRIGGER artifact_references_during_backup_require_pin
            BEFORE INSERT ON artifact_references
            WHEN EXISTS (
                SELECT 1
                FROM artifact_backup_sets b
                WHERE b.state = 'building'
                  AND NOT EXISTS (
                      SELECT 1 FROM artifact_backup_pins p
                      WHERE p.snapshot_id = b.snapshot_id AND p.sha256 = NEW.sha256
                  )
            )
            BEGIN
                SELECT RAISE(ABORT, 'new artifact reference is not covered by the active backup pin set');
            END
            """,
            """
            CREATE TRIGGER artifact_objects_purge_requires_no_backup_pins
            BEFORE UPDATE OF state ON artifact_objects
            WHEN NEW.state = 'purge_pending' AND EXISTS (
                SELECT 1
                FROM artifact_backup_pins p
                JOIN artifact_backup_sets b ON b.snapshot_id = p.snapshot_id
                WHERE p.sha256 = OLD.sha256 AND b.state IN ('building', 'complete')
            )
            BEGIN
                SELECT RAISE(ABORT, 'artifact is pinned by an active or retained backup');
            END
            """,
        ),
    ),

    Migration(
        version=16,
        migration_id="016_artifact_purge_jobs",
        statements=(
            """
            CREATE TABLE artifact_purge_jobs (
                job_id TEXT PRIMARY KEY,
                sha256 TEXT NOT NULL,
                state TEXT NOT NULL CHECK (state IN ('claimed', 'deleting', 'completed')),
                created_at TEXT NOT NULL,
                deletion_started_at TEXT,
                completed_at TEXT,
                CHECK (
                    (state = 'claimed' AND deletion_started_at IS NULL AND completed_at IS NULL)
                    OR (state = 'deleting' AND deletion_started_at IS NOT NULL AND completed_at IS NULL)
                    OR (state = 'completed' AND deletion_started_at IS NOT NULL AND completed_at IS NOT NULL)
                ),
                FOREIGN KEY (sha256) REFERENCES artifact_objects(sha256) ON DELETE RESTRICT
            )
            """,
            "CREATE UNIQUE INDEX artifact_purge_jobs_active_object_idx ON artifact_purge_jobs(sha256) WHERE state IN ('claimed', 'deleting')",
            "CREATE INDEX artifact_purge_jobs_object_history_idx ON artifact_purge_jobs(sha256, created_at)",
            """
            CREATE TRIGGER artifact_purge_jobs_require_pending_object
            BEFORE INSERT ON artifact_purge_jobs
            WHEN NOT EXISTS (
                SELECT 1 FROM artifact_objects
                WHERE sha256 = NEW.sha256 AND state = 'purge_pending'
            )
            BEGIN
                SELECT RAISE(ABORT, 'purge job requires an object in purge_pending state');
            END
            """,
            """
            CREATE TRIGGER artifact_purge_jobs_state_transition
            BEFORE UPDATE ON artifact_purge_jobs
            WHEN OLD.job_id <> NEW.job_id
              OR OLD.sha256 <> NEW.sha256
              OR OLD.created_at <> NEW.created_at
              OR NOT (
                  (OLD.state = NEW.state
                    AND OLD.deletion_started_at IS NEW.deletion_started_at
                    AND OLD.completed_at IS NEW.completed_at)
                  OR (OLD.state = 'claimed' AND NEW.state = 'deleting'
                    AND OLD.deletion_started_at IS NULL
                    AND NEW.deletion_started_at IS NOT NULL
                    AND NEW.completed_at IS NULL)
                  OR (OLD.state = 'deleting' AND NEW.state = 'completed'
                    AND OLD.deletion_started_at = NEW.deletion_started_at
                    AND OLD.completed_at IS NULL
                    AND NEW.completed_at IS NOT NULL)
              )
            BEGIN
                SELECT RAISE(ABORT, 'artifact purge job state transition is invalid');
            END
            """,
            """
            CREATE TRIGGER artifact_purge_jobs_no_delete
            BEFORE DELETE ON artifact_purge_jobs
            BEGIN
                SELECT RAISE(ABORT, 'artifact purge job history is retained');
            END
            """,
            """
            CREATE TRIGGER artifact_objects_purged_requires_completed_deletion
            BEFORE UPDATE OF state ON artifact_objects
            WHEN NEW.state = 'purged' AND NOT EXISTS (
                SELECT 1 FROM artifact_purge_jobs j
                WHERE j.sha256 = OLD.sha256 AND j.state = 'deleting'
            )
            BEGIN
                SELECT RAISE(ABORT, 'artifact bytes must have a durable deletion intent before purged state');
            END
            """,
        ),
    ),

    Migration(
        version=17,
        migration_id="017_artifact_restore_maintenance_lock",
        statements=(
            """
            CREATE TABLE artifact_maintenance_lock (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                owner_id TEXT,
                acquired_at TEXT,
                CHECK (
                    (owner_id IS NULL AND acquired_at IS NULL)
                    OR (owner_id IS NOT NULL AND length(trim(owner_id)) BETWEEN 1 AND 128
                        AND acquired_at IS NOT NULL AND length(trim(acquired_at)) > 0)
                )
            )
            """,
            "INSERT INTO artifact_maintenance_lock (singleton, owner_id, acquired_at) VALUES (1, NULL, NULL)",
            """
            CREATE TRIGGER artifact_maintenance_lock_transition
            BEFORE UPDATE ON artifact_maintenance_lock
            WHEN OLD.singleton <> NEW.singleton
              OR NOT (
                  (OLD.owner_id IS NULL AND OLD.acquired_at IS NULL
                    AND NEW.owner_id IS NOT NULL AND NEW.acquired_at IS NOT NULL)
                  OR (OLD.owner_id IS NOT NULL AND OLD.acquired_at IS NOT NULL
                    AND NEW.owner_id IS NULL AND NEW.acquired_at IS NULL)
              )
            BEGIN
                SELECT RAISE(ABORT, 'artifact maintenance lock transition is invalid');
            END
            """,
            """
            CREATE TRIGGER artifact_maintenance_lock_no_delete
            BEFORE DELETE ON artifact_maintenance_lock
            BEGIN
                SELECT RAISE(ABORT, 'artifact maintenance lock row is permanent');
            END
            """,
        ),
    ),
    Migration(
        version=18,
        migration_id="018_operation_policy_decision_reference",
        statements=(
            """
            ALTER TABLE operations
            ADD COLUMN policy_decision_ref TEXT
            CHECK (
                policy_decision_ref IS NULL
                OR length(trim(policy_decision_ref)) BETWEEN 1 AND 256
            )
            """,
        ),
    ),
    Migration(
        version=19,
        migration_id="019_desktop_resource_kind",
        statements=(
            """
            CREATE TABLE resource_leases_v19 (
                lease_id TEXT PRIMARY KEY,
                resource_id TEXT NOT NULL,
                resource_kind TEXT NOT NULL CHECK (
                    resource_kind IN (
                        'file', 'worktree', 'terminal', 'browser_tab', 'desktop',
                        'notebook_kernel', 'execution_session', 'other'
                    )
                ),
                workspace_id TEXT NOT NULL,
                task_id TEXT NOT NULL,
                agent_id TEXT NOT NULL,
                attempt_id TEXT NOT NULL,
                execution_session_id TEXT NOT NULL,
                access_mode TEXT NOT NULL CHECK (access_mode IN ('shared_read', 'exclusive')),
                fencing_token INTEGER NOT NULL CHECK (fencing_token >= 1),
                status TEXT NOT NULL CHECK (status IN ('active', 'released', 'expired', 'revoked')),
                issued_at TEXT NOT NULL,
                heartbeat_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                closed_at TEXT,
                version INTEGER NOT NULL CHECK (version >= 1),
                CHECK (heartbeat_at >= issued_at),
                CHECK (expires_at > heartbeat_at),
                CHECK (
                    (status = 'active' AND closed_at IS NULL)
                    OR (status <> 'active' AND closed_at IS NOT NULL)
                ),
                UNIQUE (workspace_id, resource_id, fencing_token),
                FOREIGN KEY (task_id) REFERENCES tasks(task_id) ON DELETE RESTRICT,
                FOREIGN KEY (agent_id) REFERENCES agents(agent_id) ON DELETE RESTRICT
            )
            """,
            """
            INSERT INTO resource_leases_v19 (
                lease_id, resource_id, resource_kind, workspace_id, task_id,
                agent_id, attempt_id, execution_session_id, access_mode,
                fencing_token, status, issued_at, heartbeat_at, expires_at,
                closed_at, version
            )
            SELECT
                lease_id, resource_id, resource_kind, workspace_id, task_id,
                agent_id, attempt_id, execution_session_id, access_mode,
                fencing_token, status, issued_at, heartbeat_at, expires_at,
                closed_at, version
            FROM resource_leases
            """,
            "DROP TABLE resource_leases",
            "ALTER TABLE resource_leases_v19 RENAME TO resource_leases",
            "CREATE INDEX resource_leases_active_lookup_idx ON resource_leases(workspace_id, resource_id, status, access_mode)",
            "CREATE INDEX resource_leases_owner_idx ON resource_leases(task_id, attempt_id, execution_session_id)",
            """
            CREATE TRIGGER resource_lease_conflict_insert
            BEFORE INSERT ON resource_leases
            WHEN NEW.status = 'active' AND EXISTS (
                SELECT 1 FROM resource_leases existing
                WHERE existing.workspace_id = NEW.workspace_id
                  AND existing.resource_id = NEW.resource_id
                  AND existing.status = 'active'
                  AND (NEW.access_mode = 'exclusive' OR existing.access_mode = 'exclusive')
            )
            BEGIN
                SELECT RAISE(ABORT, 'resource lease conflict');
            END
            """,
            """
            CREATE TRIGGER resource_lease_conflict_update
            BEFORE UPDATE OF workspace_id, resource_id, access_mode, status ON resource_leases
            WHEN NEW.status = 'active' AND EXISTS (
                SELECT 1 FROM resource_leases existing
                WHERE existing.workspace_id = NEW.workspace_id
                  AND existing.resource_id = NEW.resource_id
                  AND existing.status = 'active'
                  AND existing.lease_id <> NEW.lease_id
                  AND (NEW.access_mode = 'exclusive' OR existing.access_mode = 'exclusive')
            )
            BEGIN
                SELECT RAISE(ABORT, 'resource lease conflict');
            END
            """,
        ),
    ),

    Migration(
        version=19,
        migration_id="019_desktop_resource_leases",
        statements=(
            """
            CREATE TABLE resource_leases_v19 (
                lease_id TEXT PRIMARY KEY,
                resource_id TEXT NOT NULL,
                resource_kind TEXT NOT NULL CHECK (
                    resource_kind IN (
                        'file', 'worktree', 'terminal', 'browser_tab', 'desktop',
                        'notebook_kernel', 'execution_session', 'other'
                    )
                ),
                workspace_id TEXT NOT NULL,
                task_id TEXT NOT NULL,
                agent_id TEXT NOT NULL,
                attempt_id TEXT NOT NULL,
                execution_session_id TEXT NOT NULL,
                access_mode TEXT NOT NULL CHECK (access_mode IN ('shared_read', 'exclusive')),
                fencing_token INTEGER NOT NULL CHECK (fencing_token >= 1),
                status TEXT NOT NULL CHECK (status IN ('active', 'released', 'expired', 'revoked')),
                issued_at TEXT NOT NULL,
                heartbeat_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                closed_at TEXT,
                version INTEGER NOT NULL CHECK (version >= 1),
                CHECK (heartbeat_at >= issued_at),
                CHECK (expires_at > heartbeat_at),
                CHECK (
                    (status = 'active' AND closed_at IS NULL)
                    OR (status <> 'active' AND closed_at IS NOT NULL)
                ),
                UNIQUE (workspace_id, resource_id, fencing_token),
                FOREIGN KEY (task_id) REFERENCES tasks(task_id) ON DELETE RESTRICT,
                FOREIGN KEY (agent_id) REFERENCES agents(agent_id) ON DELETE RESTRICT
            )
            """,
            "INSERT INTO resource_leases_v19 SELECT * FROM resource_leases",
            "DROP TABLE resource_leases",
            "ALTER TABLE resource_leases_v19 RENAME TO resource_leases",
            "CREATE INDEX resource_leases_active_lookup_idx ON resource_leases(workspace_id, resource_id, status, access_mode)",
            "CREATE INDEX resource_leases_owner_idx ON resource_leases(task_id, attempt_id, execution_session_id)",
            """
            CREATE TRIGGER resource_lease_conflict_insert
            BEFORE INSERT ON resource_leases
            WHEN NEW.status = 'active' AND EXISTS (
                SELECT 1 FROM resource_leases existing
                WHERE existing.workspace_id = NEW.workspace_id
                  AND existing.resource_id = NEW.resource_id
                  AND existing.status = 'active'
                  AND (NEW.access_mode = 'exclusive' OR existing.access_mode = 'exclusive')
            )
            BEGIN
                SELECT RAISE(ABORT, 'resource lease conflict');
            END
            """,
            """
            CREATE TRIGGER resource_lease_conflict_update
            BEFORE UPDATE OF workspace_id, resource_id, access_mode, status ON resource_leases
            WHEN NEW.status = 'active' AND EXISTS (
                SELECT 1 FROM resource_leases existing
                WHERE existing.workspace_id = NEW.workspace_id
                  AND existing.resource_id = NEW.resource_id
                  AND existing.status = 'active'
                  AND existing.lease_id <> NEW.lease_id
                  AND (NEW.access_mode = 'exclusive' OR existing.access_mode = 'exclusive')
            )
            BEGIN
                SELECT RAISE(ABORT, 'resource lease conflict');
            END
            """,
        ),
    ),

)
