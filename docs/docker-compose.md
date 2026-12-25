# Docker Compose deployment

## Supported deployment target

The supported first deployment target is a **single Linux host running Docker Engine and Docker Compose v2**. The service uses host networking so the browser extension can reach the ingress at the host's loopback address while the application itself continues to bind only to `127.0.0.1`.

This is intentional: the current ingress rejects non-loopback clients and validates the exact loopback Host header. Do not replace host networking with a published bridge port or bind the service to `0.0.0.0` without a separately reviewed transport/security design.

Docker Desktop host-network behavior is not part of the validated target. Multi-host deployments, NFS/network filesystems, and distributed locking are unsupported.

## What Compose provisions

`compose.yaml` builds and runs the existing `age_new.browser_ingress` entry point. It does not add a new application API or deployment controller.

| Named volume | Container path | Purpose |
| --- | --- | --- |
| `age_new_data` | `/var/lib/age-new/data` | Active SQLite database |
| `age_new_journal` | `/var/lib/age-new/journal` | Tombstone journal and head anchor |
| `age_new_backups` | `/var/lib/age-new/backups` | Operator-managed SQLite backups and metadata |
| `age_new_artifacts` | `/var/lib/age-new/artifacts` | Live artifact object store |
| `age_new_artifact_backups` | `/var/lib/age-new/artifact-backups` | Retained artifact backup objects |
| `age_new_control` | `/var/lib/age-new/control` | Stable artifact maintenance control DB |

The current browser-ingress process directly consumes only the active DB and tombstone journal paths. Artifact, backup, and maintenance-control paths are mounted as durable locations for separately configured persistence/operations code; the ingress does not automatically configure those APIs from environment variables. Every purge worker and restore coordinator must still be explicitly injected with the same stable `ArtifactMaintenanceDatabase` file, as described in the [recovery runbook](./deployment-recovery-runbook.md).

Named volumes are separate lifecycle boundaries, not independent disaster copies: they may reside on the same host disk. Maintain independently verified off-host backups.

## Configure and start

From the repository root on the Linux host:

1. Install Docker Engine and the Docker Compose v2 plugin.
2. Create the local environment file and restrict its permissions:

   ```sh
   cp .env.example .env
   chmod 600 .env
   ```

3. Set all required values in `.env`:
   - `AGE_NEW_DB_PATH` and `AGE_NEW_TOMBSTONE_JOURNAL_PATH` should retain the container paths in the example.
   - `AGE_NEW_EXTENSION_ID` must be the exact 32-character Chrome extension ID (characters `a` through `p`).
   - `AGE_NEW_BROWSER_BRIDGE_TOKEN` must be a newly generated secret of at least 32 characters. Generate one with `python -c "import secrets; print(secrets.token_urlsafe(48))"`.
   - `AGE_NEW_WORKSPACE_ID` must identify an existing, explicitly provisioned Workspace. Compose does not create one.
   - `AGE_NEW_BROWSER_BRIDGE_PORT` defaults to `8766`.
4. Build the image:

   ```sh
   docker compose build
   ```

5. Initialize the tombstone journal once as an explicit bootstrap action. This command is safe to repeat only when the existing journal and head anchor are both valid; it fails closed on partial or invalid state:

   ```sh
   docker compose run --rm --no-deps --entrypoint python age-new -c 'from pathlib import Path; from age_new.persistence import TombstoneJournal; p=Path("/var/lib/age-new/journal/tombstones.jsonl"); p.parent.mkdir(parents=True, exist_ok=True); TombstoneJournal(p).initialize()'
   ```

   Never add this initialization to the normal container startup command. A missing journal or head anchor during ordinary startup is a recovery incident, not a signal to create a new empty history.
6. Start the service:

   ```sh
   docker compose up -d
   docker compose ps
   docker compose logs --tail=100 age-new
   ```

The process initializes SQLite, replays and validates the journal, and verifies/rebuilds the Context Graph before opening its loopback listener. A startup failure must be investigated; do not remove or recreate the journal volume to make the container start.

## Runtime and security properties

- Linux host networking shares the host network namespace, so this container does not receive Docker bridge-network isolation. The process binds to host loopback only, retains the ingress's existing loopback-client and Host-header checks, and exposes no listener on a public interface. Run only the reviewed image; the endpoint remains `http://127.0.0.1:8766` by default.
- The host port must be unused. No Docker port-publishing rule is configured.
- The image runs as UID/GID 10001, has a read-only root filesystem, drops Linux capabilities, enables `no-new-privileges`, and provides only a small `/tmp` tmpfs.
- Compose restarts the service unless an operator explicitly stops it. Docker's `json-file` logs are rotated at 10 MiB per file with five files retained; export logs separately if longer retention is required.
- The health check verifies that a TCP listener accepts loopback connections. It is a liveness/socket check, not a semantic database, journal, or graph health attestation.
- The pairing token belongs in the untracked `.env` file or a future deployment secret manager. Never commit it or put it in command-line arguments.
- Do not expose the ingress on a public interface or reverse proxy it.

## Automated deployment smoke test

GitHub-hosted CI runs `bash scripts/test-docker-compose.sh` on a Linux runner. The test uses an isolated Compose project name and a dedicated non-default loopback port. It validates the Compose model, builds the image, bootstraps a fresh tombstone journal, starts the actual ingress, checks the configured non-root/read-only/host-network properties, verifies the listener and durable DB/journal files, submits a synthetic authenticated browser observation, verifies its Event Store and active Context Graph receipt, restarts the container, confirms the event/projection remain durable, then removes the journal head anchor in the isolated test volume and verifies ordinary startup fails without recreating it.

The script refuses to overwrite an existing `.env` and removes only its uniquely named CI Compose project's containers and volumes. It validates SQLite integrity and the tombstone journal/head anchor before and after restart. It does not test host power-loss behavior, off-host backup recovery, physical purge, browser-extension pairing, or production storage durability. Those remain deployment acceptance exercises.

## Stop and preserve data

Stop the service without deleting persistent volumes:

```sh
docker compose down
```

Do **not** use `docker compose down --volumes` for routine shutdown or upgrades. That command deletes the named volumes and their data.

For backup, restore, artifact maintenance, and cutover, follow the [deployment and disaster-recovery runbook](./deployment-recovery-runbook.md). The stable maintenance-control DB must remain outside the catalog DB restore target. Keep writers and purge workers quiesced during restore/cutover and retain the same maintenance lock owner until validation is complete.

Physical artifact purge remains an explicitly invoked bounded maintenance operation. Compose does not schedule it and startup/health checks never invoke it.
