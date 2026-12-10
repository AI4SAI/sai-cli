# Default identity login directory

Status: site artifact with local shell tests; deployment is a separate gate.

`site/shell/default_workdir.bash` is sourced by the site's existing shared
interactive profile. It is not installed by the CLI wheel and does not add a
`sai` command. The established default identity remains a Portal-owned preference
projected into Slurm; this fragment selects a directory from that applied native
fact and the account hierarchy.

The fragment queries the local Slurm cluster name, then requests only the
current Unix user's `OnlyDefaults` associations for that cluster. Slurm's
`Lineage` field carries the account ancestry even when an ordinary user cannot
read the parent account record. Both native requests have a two-second timeout.
No credentials, identity database, broad site-agent API, per-user pointer,
background worker, or additional cache is involved.

The same native read exports the applied Account for the login summary and
managed `sai status` / TUI Overview. It is not a new preference or a persisted identity cache. An
explicit initial directory remains unchanged; the summary can still report
the native account and let Portal verify its current permission.

| Applied default | Canonical directory |
| --- | --- |
| Own personal account | `/home/<user>` |
| Organization account | `/org/<account>/<user>` |
| Project account with one organization parent | `/org/<parent>/<project>` |

All returned rows must match the current user and cluster and resolve to one
path. Conflicting, missing, or malformed facts fail without guessing another
identity. Slurm associations and filesystem permissions keep their existing
authorization roles; directory selection grants no access.

The automatic change happens once, only in an initial interactive login shell
that is still in Home. Root, jobs, noninteractive SSH, nested shells, and an
explicit initial directory retain their current location. Native failures or an
inaccessible target leave the current directory intact and display one bounded
diagnostic. `$HOME` is never changed.

## Interactive shell prompt preview

In interactive non-root shells, the fragment also installs an idempotent
`PROMPT_COMMAND` hook that prefixes `PS1` with the expected submission charging
account for the current physical directory:

- `[acct:<account>] ` when `<account>` is inferred from `/home/<user>`,
  `/org/<org>/...`, or `/org/<org>/proj-<project>/...`;
- `[acct:<default> (default)] ` in an unrecognized directory when
  `_SAI_LOGIN_ACCOUNT` holds a resolved native default account;
- `[acct:unresolved] ` in an unrecognized directory when no native default
  account was resolved.

The prompt badge is a preview only. It preserves existing string or array
`PROMPT_COMMAND` entries, user `shopt` settings (including `nocasematch` and
`nopromptvars`) and the previous command's exit status, leaves
noninteractive shells and script output untouched, never exports `SBATCH_ACCOUNT`
or mutates `_SAI_LOGIN_ACCOUNT`, and caches `$PWD` so repainting an unchanged
prompt or changing directories makes no scheduler or network round trip. An
explicit `-A`/`--account` or `--chdir` on a submission command still takes
precedence in `job_submit.lua`.

## Release boundary

Stage a versioned candidate in an existing shared site-runtime tree, verify it
through an explicit path as an ordinary user, and switch the existing profile's
reference atomically. This feature requires no new top-level mount. A shared
profile switch affects all its consumers, even when the operator runs the
command from one login node.

Before promotion, verify actual personal, organization, and project defaults;
fresh interactive SSH; repeated sourcing; nested shells; noninteractive SSH;
missing directories; and unavailable native services. Keep the previous profile
and fragment checksums as a rollback pair. Directory layout migration and CLI
authentication remain separate ownership boundaries.

The Slurm hook uses the same account precedence for submission and relevant
updates: an account supplied by the current operation, the account implied by
the resulting working directory, then a context-specific fallback. Submission
falls back to Slurm's default account. A modification falls back to the job's
existing account so an unresolved new directory cannot silently reassign
billing. Deliver the login behavior before enabling that account selection
policy: a user left in Home would otherwise select their personal account even
with an organization default.
