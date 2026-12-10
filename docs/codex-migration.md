# Codex One-Click Migration and Distributed Research Catalog

Migrate local Codex sessions, SQLite databases, memories, custom skills, attachments,
and sidebar project trees from Windows, macOS, or Linux to a SAI host — without
uploading terabyte-scale raw experimental datasets to cloud storage.

## Two Zero-Friction Ways to Run

Both entrypoints share the same zero-dependency Python 3.9+ core (`src/sai_cli/codex_migrate/`).

### 1. With `sai-cli` installed

```bash
# Preview first (read-only export, parallel upload, remote dry-run — no target changes)
sai migrate codex run --target sai --format table

# Apply with automatic pre-import backup, project tree recovery, catalog generation, and verify
sai migrate codex run --target sai --apply --provider sai --format table
```

### 2. Without installing `sai-cli` (Windows PowerShell or standalone Python 3.9+)

Export or obtain the single zero-dependency `codex_migrate.py` file:

```bash
sai migrate codex export-standalone --output codex_migrate.py
# or from a source checkout:
python3 scripts/build_codex_migrate_standalone.py --output codex_migrate.py
```

Place `codex_migrate.py` next to `scripts/Migrate-CodexToSai.ps1` (only Python 3.9+ and
OpenSSH `ssh` are required on the workstation — nothing needs to be preinstalled on the server):

```powershell
# Preview first
.\Migrate-CodexToSai.ps1 -Target sai

# Apply with Windows cloud drive view and extra raw-data location registered in the catalog
.\Migrate-CodexToSai.ps1 -Target sai -Apply -CloudDrive Z: `
    -Dataset 'POI_ISO=D:\RawData\ISO_POI:authoritative_raw_data'
```

Or run the single Python file directly on any OS:

```bash
python codex_migrate.py run --target sai --apply --provider sai
```

## Step-by-Step Subcommands

Every stage can also be run individually via `sai migrate codex <action>` or `python codex_migrate.py <action>`:

| Action | Purpose |
|---|---|
| `export` | Read-only snapshot of `~/.codex` and `~/.agents/skills` into one verified `.zip` bundle. |
| `upload` | Multi-stream parallel chunked SSH upload (default 8 streams x 48 MB, per-chunk SHA-256, automatic resume and remote reassembly). |
| `import` | Server-side merge (`--preview` default, `--apply` writes after automatic backup), restores sidebar project trees, `cwd`, `project_id`, `history_base` & SQLite byte offsets, and generates the distributed data catalog. |
| `verify` | Read-only audit of SQLite `integrity_check` / `foreign_key_check`, rollout paths, project roots, turn/projection/history_base byte offsets, and catalog files. |
| `rollback` | Offline in-place surgical rollback (stop Codex first), or zero-mutation isolated-copy recovery via `--restore-to <isolated_dir>`. |
| `run` | End-to-end `export -> upload -> remote self-deploy -> import -> verify`. |
| `export-standalone` | Emits one standalone zero-dependency Python 3.9+ `codex_migrate.py`. |

## What Is Migrated vs Excluded

Migrated:
- Active and archived rollouts (`.jsonl` and Zstd-compressed `.jsonl.zst`), multi-segment `history_base` chains, and subagent `header.id` / `session_id` ownership
- All 4 Codex SQLite database classes (`state_*.sqlite`, `thread_history_*.sqlite`, `memories*.sqlite`, `goals*.sqlite`) via consistent online `sqlite3.Connection.backup()`
- `AGENTS.md`, `memories/`, custom skills under `~/.codex/skills` and `~/.agents/skills`, `attachments/`, `visualizations/`, `plans/`, and merged `session_index.jsonl` / `history.jsonl`
- Sidebar `projects` and `project_roots`, preserving order and restoring every thread's `project_id` and `cwd` from its original working directory

Strictly excluded before opening:
- Credentials, tokens, keys, `.env*`, `auth.json*`, `installation_id`, `mcp-oauth-locks`
- Local/host configs (`config.toml*`, `hooks.json*`, `.codex-global-state.json`, `models.json`)
- Official `.system` skills, OpenAI plugin caches (`plugins/`), logs/queues/locks (`logs_*.sqlite`, `queue_*.sqlite`, `*.wal`, `*.shm`, `*.lock`)
- Machine-local database tables (`remote_control_enrollments`, `external_agent_config_imports`, `backfill_state`, `rollout_migration_*`)
- POSIX symbolic links and Windows NTFS junctions / reparse points (`FILE_ATTRIBUTE_REPARSE_POINT`)

## Sidebar Project Tree and Distributed Research Data Catalog

Desktop Codex historically groups chats by matching each thread's `cwd` against
`project_roots`. During `import`:

1. Each project receives a cloud workspace under `--project-root` (default `/home/<user>/research/projects/<project>`), or an explicit target given via `--map OLD=NEW`.
2. `project_roots.path` is updated to real Linux workspace paths so zero broken Windows paths remain.
3. Threads whose original `cwd` matched a project root have their `project_id`, `cwd`, `session_meta`, and `turn_context` paths restored together, while SQLite `rollout_byte_offset`, `rollout_end_byte_offset`, `next_rollout_byte_offset`, and `history_base.end_byte_offset` are synchronized to exact new line boundaries. Original message bodies are copied byte-for-byte untouched.
4. Threads whose original `cwd` did not belong to any project root stay ungrouped (`project_id = NULL`) and fall back to `--fallback-cwd` (default user home) without guessing.
5. Existing server threads and files are preserved untouched; differing existing docs such as `MEMORY.md` are kept intact with the imported copy saved alongside (`MEMORY.migrated-<timestamp>.md`).

To avoid blindly uploading multi-terabyte raw data or creating OneDrive sync conflicts,
`import --apply` generates:
- `<project-root>/catalog.json` (`sai-research-data-catalog/v1`): registers each project's cloud workspace (POSIX path + optional Windows drive view such as `Z:\research\projects\<project>`), origin local directories, and extra `--dataset PROJECT=PATH[:ROLE]` raw-data locations with explicit authoritative owners and sync policies.
- `<cloud-workspace>/DATA-LOCATIONS.md`: concise per-project index readable by both researchers and Agents.

## Zstd Compatibility

Export always preserves `.jsonl.zst` files verbatim (even on Windows machines without
`zstd` or `zstandard` installed). During server-side `import`, decompression automatically
uses the first available backend: Python 3.14+ `compression.zstd`, `zstandard`, `pyzstd`,
or the system `zstd` / `unzstd` CLI. If a bundle contains `.jsonl.zst` files and no Zstd
backend is installed on the target host, `import` exits with an actionable installation hint.

## Backup and Rollback

Every `import --apply` acquires an exclusive lock, writes an atomic write-ahead `journal.json`
under `<codex-home>/migration-backups/<timestamp>-<id>/` **before** modifying any target file or
database, and merges incrementally inside SQLite `BEGIN IMMEDIATE` transactions so concurrent
target sessions are never overwritten.

If an import is interrupted mid-way, either roll back its saved backup directory directly or
re-run `import --apply` (which automatically recovers any incomplete prior journal before
applying cleanly, leaving zero orphaned files or rows).

```bash
# 1. Offline in-place rollback (stop all Codex processes first):
sai migrate codex rollback <backup-dir>
# or standalone:
python3 codex_migrate.py rollback <backup-dir>

# 2. Isolated-copy recovery (safe when target CODEX_HOME cannot be guaranteed offline):
sai migrate codex rollback <backup-dir> --restore-to /path/to/empty-isolated-dir
```

**Offline boundary, pure read-only isolated-copy snapshot, and cutover guidance:** native Codex does not expose a single whole-`CODEX_HOME` cross-process exclusive lock covering SQLite databases, rollout transcripts, and JSONL indexes simultaneously. Default in-place `rollback` is therefore an **offline recovery** operation (active-writer detection is a best-effort safety guard that defers/halts destructive steps when open writers are seen, not a substitute for stopping Codex).

Whenever live Codex processes may still be active, use `--restore-to <isolated-dir>`:

- **Strictly zero source writes (including cleanly closed WAL DBs):** `--restore-to` never calls `sqlite3.connect()` on the live source directory. It performs pure OS-level read-only file copies (`open(..., "rb")` of main SQLite files plus any existing `-wal`/`-journal` sidecars) into a private `0700` staging directory inside `<isolated-dir>`, verifies before/after stat + SHA-256 stability, recovers and checkpoints WAL inside the isolated directory, and verifies SQLite integrity + foreign keys. If source files keep changing across retries, `--restore-to` cleans up partial files and returns `status: "deferred_source_changed"` with `live_target_modified: false` rather than emitting a corrupt copy.
- **Private permissions independent of `umask`:** `<isolated-dir>` and all subdirectories are created strictly `0700`; all copied/generated files are created privately from byte 0 as `0600` (preserving owner executable bits as `0700`, with zero group/other permissions).
- **Detached cold-cutover verification:** `--restore-to` keeps original final paths for cold cutover and writes `<isolated-dir>/restore-report.json` with `cold_cutover_mapping`. Running `sai migrate codex verify --codex-home <isolated-dir>/codex` strictly maps managed `CODEX_HOME` rollout/attachment paths into `<isolated-dir>/codex` (never falling back to the original directory) while preserving real external project `cwd` paths untouched, so `verify` succeeds even after moving or removing the original directory.
- **Point-in-time snapshot boundary & pre-cutover checklist:** `--restore-to` captures a point-in-time copy of live `CODEX_HOME` and does not block later Codex writes. Before swapping `<isolated-dir>/codex` into place, stop all Codex processes, check/export any sessions created or updated on live `CODEX_HOME` after the snapshot (or re-run offline in-place `rollback <backup-dir>` once Codex is fully stopped), and note the extra disk space required for the isolated copy.

Rollback is surgical and drift-safe: threads created on the server after migration, migrated
threads that the user subsequently continued or renamed, and edited files or active projects are
preserved intact and reported explicitly rather than overwritten.

When re-importing an updated export from the same source whose threads gained newer turns,
`import` detects content/turn differences instead of skipping them as identical (reporting them
in `thread_conflicts`; pass `--update-existing` to safely fast-forward unmodified target threads).
