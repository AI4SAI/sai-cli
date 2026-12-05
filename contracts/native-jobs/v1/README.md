# Local native jobs

`sai jobs local` reads the queue under the caller's Unix identity. Shared site
builds may include the architecture-matched `sai-slurm-jobs` companion, which
reads only list fields from the installed Slurm library. Other installations
run `squeue --json --local`. Both use the same projection, filters and display.
The native companion's build and version boundary is documented in
[its source directory](../../../site/native-jobs/README.md).
The installed native environment selects the cluster. No SAI configuration,
token, account-summary request or gateway is needed. Explicit remote connection
options are rejected; an unavailable native client never triggers an API fallback.

## Selection and presentation

```bash
sai jobs local --format table
sai jobs local -A research --format table
sai jobs local -A research --with-subaccounts --format table
sai jobs local -p gpu-standard -t R,PD
sai jobs local -u alice,bob --limit 100
```

The short flags and their long forms preserve the familiar helper's semantics:
`-A/--account/--accounts`, `-u/--user/--users`, `-p/--partition`, `-q/--qos`,
`-t/--states/--status`. No filters means the effective Unix user, resolved by
UID rather than `USER` or `LOGNAME`. An explicit account, partition, QOS or state
filter selects matching jobs visible through native Slurm; it does not also
implicitly narrow to the caller. `-u '*'` explicitly omits the user filter.
This is native visibility, not evidence of Portal membership or business rights.
`SQUEUE_*` environment defaults are removed so they cannot silently change the
declared query. Native Slurm configuration is retained; SAI credentials are not
passed to the subprocess. Values are argv elements, never shell source.

`--with-subaccounts` explicitly expands one `-A` account to its native subtree.
The `sqa`/`ja` aliases use this for the applied login account: an organization
queue includes its child-project accounts; a leaf project remains that project.
Plain `-A` remains an exact native account filter. The option requires one root,
not a comma-separated list, and never derives an account from the current path
or Unix group.

Expansion reads local cluster metadata with `scontrol --json ping`, then uses
`sacctmgr show assoc WithSubAccounts` for that cluster and root. The caller's
native visibility applies. The cluster's root account has lineage `/`, so its
subtree uses the visible associations in that cluster. Only exact account
ancestors count in each lineage. A user or partition suffix cannot select a
sibling account. Missing/incomplete hierarchy fails
rather than falling back to a root-only or unfiltered queue. One subsequent
native queue query reads the resolved accounts. Its cluster
and returned job accounts must match that scope. Association output is bounded
to 1 MiB and each native process uses the configured timeout. These extra reads
only accompany `--with-subaccounts`. The library reader additionally resolves
the cluster name from the controller configuration when the queue is empty.
No daemon, hierarchy cache, credential or authorization service is added.

JSON is the default; human tables and JSON use the same normalized observation.
There is no default row truncation. Explicit `--limit` (1–100000) reports
`has_more`; no cursor or cached snapshot is implied. The queue read has a
60-second default deadline. Other native reads default to 10 seconds. An explicit
`--timeout` before or after the command applies to both, up to 120 seconds.
The reader requests compact JSON and processes one
job at a time. The 32 MiB bound applies to an individual job or header value.
Queue length has no aggregate byte limit. Diagnostics are bounded to 64 KiB.
Incomplete documents, malformed rows and failed native commands produce no
partial queue.

## JSON envelope

| Field | Meaning |
| --- | --- |
| `schema_version` | `native.jobs/v1` |
| `source`, `authority` | `squeue` or `libslurm`, and `native` |
| `cluster` | Cluster reported by Slurm, not an inferred Portal site |
| `actor` | Effective Unix `uid` and NSS `user` |
| `filters` | Effective nullable `users`, `accounts`, `partition`, `qos`, `states`; subtree reads additionally identify `account_root`, with resolved accounts in `accounts` |
| `observed_at` | UTC time when the first job was read, or when an empty queue was confirmed |
| `items`, `count` | Allowlisted job rows and number returned |
| `has_more` | Explicit limit omitted matching rows |
| `warning_count` | Native warning count; raw diagnostics are not exposed |

Rows reuse the client `JobItem` field names and validation: job/array identity,
name, native user/account, state, priority, submit/start times, elapsed/wait
seconds, partition, QOS, nodes, slots, per-node GPU request, memory request and
reason/nodelist. Unknown values remain null. Extra native script, environment,
command and filesystem-path fields are discarded.

The optional `account_restriction` object contains `code`, `account`,
`source=sai_applied_policy` and integer epoch `observed_at`. Codes are `arrears`,
`severe_arrears`, `no_compute_funding` and `admin_blocked`. It is separate SAI
account context for a `PD` job with native `AssocGrpJobsLimit`, not a financial
cause determined by Slurm. The current user association's standard `Comment`
carries the applied SAI state. The shared native reader validates the observed
association ID, cluster, user, account, partition and ancestor lineage. Its
account never selects a scope or grants access. `reason_or_nodelist` keeps the
original Slurm value.

After the normal query/filter/limit, matching results read deduplicated native
association IDs in bounded batches of at most 512 through `sacctmgr --json`.
No HTTP or Center query is added. Missing metadata means context was not
provided; it does not mean funds are available. An unavailable or invalid native
association read emits one fixed `account_restrictions_unavailable` stderr
diagnostic and leaves the native result intact. Raw remarks and internal IDs
never enter that diagnostic. The TUI subprocess currently captures successful
command stderr without displaying it; the job result remains usable.

Tables combine the short native label with the observed account state. Enter
details keep the native code and identify the separate SAI account restriction
and account. The private `pending_reason` field used by earlier `0.2.0a2`
development builds is retired and ignored; custom state descriptions and user
job comments never supply financial context. The administrative association
metadata is distinct from those user-editable job fields.

`job_id` is the decimal array base when present, otherwise the native job ID.
`array_task_id` preserves task zero and may contain a bracketed native array
range for a grouped pending row. It must not be mistaken for an exact remote
allocation or managed-Run selector. `state` uses existing short names for known
states; unknown states remain visible. `state_label` retains all native state
tokens. Control characters in native display text are escaped as printable
text before either presentation; malformed Unicode is rejected.

Pending `start_time` is not promoted from a scheduler forecast into an actual
start; its wait is measured from submission. Running/suspended duration follows
native start/suspend/previous-active-time fields. Missing or inconsistent timing
remains unknown. JSON times are UTC; human tables use the caller's local time
without a timezone suffix, matching the original helper. `slots` preserves the helper's convention of
pending requested tasks and otherwise CPU slots. `gpus_per_node` is the native
per-node request, including typed GPU requests; MPS/shards are not physical GPU
counts. `mem_per_unit` labels CPU, node or GPU request units explicitly.
None of these observations is measured utilization or a financial fact.

`errors` from Slurm, a nonzero exit, timeout, missing client, malformed response
or oversized output is a bounded failure with no successful stdout. A valid
empty queue remains empty; Slurm's usual "Zero jobs to dump" warning is counted.
Local query support is tested separately from shared helper activation and
ordinary-user live acceptance.
