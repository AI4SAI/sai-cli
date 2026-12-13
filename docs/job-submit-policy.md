# Slurm Job Submit Policy

Status: site artifact; deployment and verification are recorded per revision.

## Purpose

`site/slurm/job_submit.lua` moves a small set of SAI GPU submission checks from
late TaskProlog cancellation to immediate controller-side feedback. It also
selects the Slurm account implied by the canonical submission directory naming
contract. Only the GPU rules use a controller-local policy file.

This is a site artifact carried by the `sai-cli` repository. It is not a CLI
job-submission command, a scheduler, or an authorization source. The control
plane remains authoritative for users, memberships, site access, account
ownership, project shape, and policy versions. Native Slurm associations remain
the final authorization boundary for account use.

## Why This Is Separate From The Local Read Gateway

The site-local read gateway serves remote CLI, Web and Agent reads over HTTPS
after verifying short-lived capabilities. Its read contract permits bounded
source latency and short caches with explicit freshness. Local CLI/TUI native
queries use the caller's Unix authority independently of this gateway.

`job_submit/lua` executes inside `slurmctld`. Slurm 26.05.1 serializes calls
through a Lua mutex while controller locks may be held. A synchronous gateway
call would therefore turn daemon restarts, queueing, garbage collection,
cache misses, and timeout tails into scheduler-wide submission stalls. Even a
Unix socket would remove network routing without removing that failure domain.

The existing owners publish through separate native paths:

```text
control plane
  +-- signed capabilities --> site-local read gateway --> sai-cli / TUI
  +-- versioned GPU rules --> local Lua policy file --> job_submit.lua
  +-- account state --> standard association Comment --> native readers / Lua
```

The privileged password `authn-relay` is a third, separate service. Its reset
credential and failure domain must never be exposed to the CLI, read gateway,
or controller plugin.

## Applied account restriction diagnostics

Center owns the current account restriction. Its existing resource-limit,
membership and parent-account flows project that state to standard Slurm
association `Comment` fields. The shared `sai_compute_restrictions` module
encodes a bounded managed prefix with the source account, association identity,
owner, revision and reason. The typed v2 extension is a source candidate, not
deployed. It adds allowlisted applied limit sources, exact ancestor association
IDs and current member metadata. Account/member/parent changes reuse the existing
writers and receipts. Source-only changes use the original row revision.
The site writer's narrow SAI helper uses the unchanged upstream C API and
preserves the original operator note through exact comparison and readback.
Clearing an account-state restriction publishes `open` through the same flows.
Numeric-limit readiness and diagnostic delivery retain separate outcomes and
retries; an annotation failure adds no computing-permission gate.

For pending `AssocGrpJobsLimit` rows, CLI and gateway readers use the job's
association ID to fetch the current user association in bounded native JSON
batches. They validate the job binding and lineage before exposing optional
`account_restriction` context. The v2 reader also exposes current limit sources
for `AssocGrpBilling` and `AssocMaxSubmitJobLimit`, using exact association and
ancestor batches with `WOPLimits`. Slurm's reason stays unchanged, and an
unavailable context read preserves the native observation. The same
standard-library module owns this projection for both readers. See
[runtime behavior](runtime-design.md) and the
[limit-context contract](../contracts/compute-limit-context/v1/README.md).

The Lua callback reads `job_desc.assoc_comment`, validates the managed prefix,
and sends a short account-state notice through `slurm.user_msg`. v1 and v2 headers
remain readable during the paired migration. Lua consumes the short reason
code without evaluating limit-source metadata. `open` is silent and makes no
claim that other scheduling conditions are satisfied. This notice
adds no rejection, changes no job field and performs no external I/O. GPU rules,
account selection and native Slurm authorization keep their existing behavior.
A notice describes account context; Slurm's return code and job receipt determine
whether submission or modification was accepted.

This integration uses unmodified upstream Slurm APIs. It requires no custom
scheduler reason, serialization extension, controller HTTPS reader, renewal
timer or dynamic policy snapshot. The static GPU policy below has its own
release lifecycle. Paired publisher, helper, reader and Lua deployment must be
verified against actual native association readback and loaded upstream binaries.
The v2 rollout and unchanged-number backfill remain pending in the
[roadmap](roadmap.md); the deployed v1 baseline does not establish v2 activation.

## Submission Rules

When a GPU TRES is requested, the submit hook applies these rules:

1. Reject explicit `--cpus-per-task` and `--cpus-per-gpu`.
2. Reject explicit `--mem`, `--mem-per-cpu`, and `--mem-per-gpu`.
3. Require a per-node GPU request. Slurm may encode `--gpus-per-node` or an
   equivalent `--gres=gpu...` request in `tres_per_node`; the hook cannot
   recover which equivalent CLI spelling produced that field.
4. Require the summed GPU count per node to be divisible by the projected
   site multiple unless the effective explicit/default QOS is in the projected
   exemption set.

For all submissions, retain an explicit account; otherwise select the account
from canonical `work_dir`, then the Slurm default. Normal explicit-account and
directory-derived selections stay quiet. Emit a billing-account notice only on
default fallback or when an explicit account conflicts with the directory-derived
account. Reject when no account is available. `sai account preview` evaluates
`sbatch` precedence locally before
submission (`-A`/`--account`, `SBATCH_ACCOUNT`, effective working directory,
then native Slurm default; script `#SBATCH` headers are not parsed), keeping
unavailable native default lookups unknown and marking the result as a preview
distinct from Slurm's recorded job account.

CPU-only jobs are not affected by the CPU or memory override checks. The first
version deliberately does not reject `--mincpus`, topology fields,
`--overcommit`, or every option that can indirectly influence CPU placement.
Adding those fields requires source validation and an explicit policy change;
they must not be inferred from the current checks.

## Submit Policy Is Not Runtime Placement

This hook decides whether Slurm may accept a resource shape and which account
the submission directory implies. It does not generate Open MPI rank maps,
inspect an allocated cpuset, change CPU binding, or repair site runtime scripts
such as `/opt/sai_config`.

An earlier seven-GPU allocation on a dual-socket eight-GPU node exposed this
boundary: Slurm allocated the requested GPUs and CPUs, but the generated
`ppr:7:node:pe=3` Open MPI mapping could not keep every rank inside one CPU
package. That was a topology-correctness defect in the post-allocation mapping
logic, not an account, authentication, or submit-hook failure. Disabling
binding would hide the defect and is not the platform fix.

The submit hook must not reject an otherwise permitted odd GPU shape merely to
mask a downstream mapper bug. A release that introduces an accepted shape or
changes its runtime mapping needs a separate placement regression on every
relevant CPU/GPU topology. Moving an existing submission rule into the controller
does not change or certify the mapper. If a site intentionally cannot support a shape, that must become an
explicit projected submission policy with an immediate user diagnostic.

## Account Projection

The plugin derives only from the canonical absolute path. It does not load an
account relation cache and does not resolve Home symlinks:

| Work directory | Derived account |
| --- | --- |
| `/home/<user>` or `/home/<user>/<subpath>` | `private-<user>` |
| `/org/<org>` or `/org/<org>/<user>` | `<org>` |
| `/org/<org>/share` or `/org/<org>/shr-<folder>` | `<org>` |
| `/org/<org>/proj-<project>` or a descendant | `proj-<project>` |

Only a direct child of `/org/<org>/` whose name starts with `proj-` is treated
as a project account. This relies on Portal's naming contract: shared folders
use `shr-*`, Slurm-backed projects use globally unique `proj-*`, and personal
Unix usernames cannot use account prefixes. An unknown `proj-*` root is still a
syntactic candidate; native Slurm association checks remain the authorization
boundary.

The retired `/home/<user>/workdir_<org>` alias is unresolved. Submission clients
make relative paths absolute, but `scontrol update WorkDir=...` forwards them
verbatim. Use an absolute WorkDir for account inference; an empty or relative
update keeps the existing account and warns. The hook collapses repeated separators,
`.` and `..` lexically without changing Slurm's WorkDir. Another user's Home or
an unknown root does not imply an account.

Only the organization/user/project identifiers follow the account naming
contract. Ordinary directory names below that identity prefix do not participate
in authorization; spaces, Unicode and punctuation do not change the account.

Account precedence is fixed for submission and relevant job modifications:

1. A non-empty account supplied in the current operation is retained; a path
   mismatch emits a warning. On modification, an empty `Account=` remains a
   native reset operation, including when WorkDir is supplied at the same time.
2. Without one, an account resolved from the resulting WorkDir is selected; a
   mismatch with the fallback account emits a warning.
3. An unresolved path keeps the context fallback. Submission uses Slurm's
   default account; a modification uses the existing job account.
4. If none of the three choices is available, reject with an account diagnostic.

The controller must not call `realpath` or touch shared storage during job
submission. An implicit current directory normally comes from the client's
physical working directory; an explicit `--chdir` symlink is interpreted by its
submitted path, not its target. Use an explicit account when those differ.
This policy selects an account; it does not prove filesystem ownership or
directory existence. Native Slurm associations and filesystem permissions
enforce those independent boundaries.

## Projection Contract

The control-plane producer emits strict JSON with this shape:

```json
{
  "schema_version": 3,
  "revision": "opaque-revision",
  "generated_at": 1785823200,
  "gpu_policy": {
    "per_node_multiple": 4,
    "exempt_qos": ["gpu-special"]
  }
}
```

`scripts/render_job_submit_policy.py` validates the GPU policy fields, renders
a Lua table, and replaces the output atomically. It does not read Portal
databases or infer memberships. Portal owns the authoritative naming and
association facts; the controller uses native Slurm authorization after the
lexical path decision.

Schema 3 is release configuration, like `slurm.conf`, rather than a short-lived
authorization grant. It contains no account or membership cache and has no
renewal timer. Portal's canonical QOS catalog produces a revision; an operator
publishes that validated revision together with the native QOS readback. QOS
rule changes require the same coordinated release. Native Slurm associations
and limits remain authoritative on every submission.

The obsolete expiring schema 2 is rejected. A missing or malformed policy file
rejects the new Lua revision at load time instead of selecting guessed rules;
Slurm retains its previous valid Lua state on a failed reload. Validate the
first installation before enabling the plugin. Ordinary publisher downtime
does not change a running, already approved site policy.

## Hot-Path Budget

The Lua state loads the static GPU policy once through `dofile`.
`slurm_job_submit` performs bounded string checks, native `assoc_comment`
inspection, direct account construction and integer arithmetic. It
performs no file read, network request,
DNS lookup, subprocess, module load, logging RPC, or filesystem metadata query.

Non-fatal account notices use one Chinese line naming the selected billing
account and the reason. When accounts differ, the reason includes the
directory-derived, default or previous account for comparison. For example:

```text
计费账户：personal-alice（显式指定，目录账户为 proj-research）
```

Accepted submissions emit a billing-account notice only on default fallback or
an explicit account conflicting with the directory-derived account. The notice
names the selected account and its reason, including comparison context for a
conflict. Normal explicit-account and directory-derived selections stay quiet.
Rejected submissions emit only the policy rejection. On job
modifications, matching `WorkDir` and unrelated updates stay quiet. Account restriction notices
also use short Chinese reasons, such as `SAI账户 org-example：资金不足`.
The selected account identifies where charges will accrue if the job runs.
Final monetary settlement remains Portal-owned. Native commands retain their
normal output, and complete correction instructions stay in the documentation.

Slurm may still prefix `slurm.user_msg` with
`sbatch: error:`. The command's exit status and job receipt determine whether
submission succeeded; a later resource or native check can still reject it.
Policy rejections use `ERROR:` and a Slurm accounting/GRES return code.
Native `scontrol` reports ordinary-job notices on stderr and array notices on
stdout; array responses may group elements under one notice. Read back each
element's Account when updating an array with different existing accounts.

## Job Modifications

Use native `scontrol update`. The Lua hook adds no account or QOS permission
system. Reservation binding can change only before allocation; changing its
name does not move already allocated resources.

| Job state | Product rule |
| --- | --- |
| Pending | Permit reservation changes once no nodes or completing flag remain. Authorized account, QOS, partition and resource changes retain native limits and the site GPU policy. |
| Running or suspended | Keep reservation binding fixed and preserve native restrictions on resource, account and QOS changes. Ordinary users can shorten time limits; increasing them requires native privilege. |
| Finished | Keep execution and billing history unchanged; a new execution requires a new submission. |

The reservation check uses the native job state and allocated nodes. A pending
job's estimated start time does not imply allocation, and a completed requeue
cycle can select another reservation. Requeue cleanup must finish first.
Same-value reservation requests and unrelated modifications remain unchanged;
an unavailable native state cannot authorize a binding change. Rejected changes
give a short Chinese/English resubmission message. The hook does not look up
prices, entitlements or financial records.

For a relevant update, merge only the four GPU request fields with the existing
job record and validate the effective QOS and GPU count together. For example,
changing a seven-GPU job from an exempt QOS to a non-exempt QOS fails; changing
both its QOS and count to a valid four-GPU request can pass. An empty `QOS=` uses
Slurm's default for the job's resulting account and partition.

Explicit CPU/memory overrides on GPU jobs retain the submission restriction.
Do not treat CPU/memory values that Slurm already assigned as new user overrides.
CPU-only updates, names, dependencies, time limits and other native operations
remain subject to Slurm permissions and state rules. An unrelated update does
not revalidate a legacy GPU request. The existing UID 0 maintenance exemption is
retained; non-root operators follow the same reservation rule. The hook does not
infer administrator status from a different caller UID or grant new privileges.

Switching between CPU-only and GPU jobs requires resubmission. On the matched
Slurm version, clearing `TRESPerNode` can succeed while leaving GPU `ReqTRES`
behind; adding GPUs retains the CPU job's CPU/memory settings. This narrow
restriction avoids accepting an inconsistent resource model. Changing a GPU
count within an existing GPU job is still validated normally.

Submission and modification call the same account policy function:

| Fields in this update | Account selection |
| --- | --- |
| `WorkDir` only | Infer from the new directory; warn when switching accounts or keeping an unresolved fallback. |
| `Account` only | Keep the supplied account; warn if it differs from the current directory. |
| Both | Keep the supplied account; compare it with the new directory. |

To change a directory while keeping a chosen account, supply both:
`scontrol update JobId=12345 WorkDir=/org/org-example/run Account=org-example`.
Empty `Account=` is left to native Slurm, which rejects it on the matched site
with association enforcement. Names, time limits, dependencies and QOS-only
updates do not infer an account. An unresolved array update leaves each
element's own account intact. Association authorization, QOS access, partition access and
scheduling limits remain Slurm's responsibility. An accepted update does not
guarantee immediate execution or preserve queue priority. Multi-job updates
retain native per-job outcomes.

Native modification behavior and validation:

- A held job's requested memory/billing TRES can still show the old values
  after changing its GPU count. A live four-to-two GPU canary received the
  correct CPU, memory and GPU allocation when it ran; use allocation readback
  for runtime claims, not the intermediate pending request.
- Hold and release behavior follows the installed upstream Slurm version.
  Include user and administrator holds in native QOS/resource-change canaries;
  this integration does not modify controller hold semantics.

## Deployment And Reload

The controller-local target layout is:

```text
/etc/slurm/job_submit.lua
/etc/slurm/sai/job_submit_policy.lua
```

First enablement or removal of `JobSubmitPlugins=lua` requires a planned
controller restart. Subsequent script updates use Slurm's built-in reload path.
Slurm checks only the main `job_submit.lua` modification time on each call, so
the safe update order is:

1. Render and validate the JSON projection outside the submission path.
2. Atomically replace `job_submit_policy.lua` on every active/standby controller.
3. Atomically install the reviewed main script, or advance its mtime to a value
   strictly greater than the previous value so Slurm reloads the Lua state.
4. Submit bounded positive and negative canaries and read controller logs.

A failed reload retains the previous valid Lua state when one exists. Keep the
previous main script and snapshot as one rollback pair; restore the snapshot
first and then advance the restored main script's mtime. Controller failover
must not expose a different revision.

If rolling back the first enablement after duplicate TaskProlog checks were
removed, restore and read back the previous TaskProlog first. Then restore the
previous controller configuration and restart `slurmctld`. Disabling the submit
plugin without restoring the former enforcement path is not a complete rollback.

Do not update the snapshot in place, place it on shared user storage, or trigger
reload before all controller-local files are durable.

## Validation Gates

Repository validation:

```bash
.venv/bin/python -m pytest tests/test_job_submit_lua.py \
  tests/test_job_submit_policy_renderer.py
python3 scripts/check_public_surface.py
```

The tests execute the actual Lua script through `liblua`, cover typed GPU TRES,
QOS exemption, every blocked CPU/memory field, explicit/path/default precedence, standard and
account-bearing projects, home aliases, suspicious paths, invalid policy loads, and
modify bypasses. Static guards prove that the submit callback contains no
runtime external I/O.

Before production enablement, run all of these separately:

- Slurm-version compatibility on a matching disposable controller config.
- At least ten times the observed peak submission rate, with no more than five
  percent throughput regression and no new long-tail controller stalls.
- `sbatch`, `salloc`, `srun`, array, heterogeneous-job, explicit/default QOS,
  typed/untyped GPU, and proxy-submission canaries.
- Account association positive and negative cases plus invalid policy files,
  malformed reload, and operation without a running publisher. Verify restart
  recovery on a single-controller site and failover when a standby is configured.
- Preserve native QOS/partition limits and verify representative existing GPU
  allocations with task-visible CPU/device readback. A change to accepted shapes
  or runtime mapping additionally requires all affected shapes and topologies,
  including odd and near-full shapes on multi-package nodes.
- Bounded TaskProlog overlap, followed by removal only after equivalent
  submit-time evidence is complete.

Local tests do not prove live `slurmctld`, accounting associations, QOS,
controller failover, GPU allocation, TaskProlog removal, or production latency.

## Upstream Evidence

The implementation is pinned to the Slurm 26.05.1 Lua contract. The relevant
upstream sources are `src/plugins/job_submit/lua/job_submit_lua.c`,
`src/lua/slurm_lua.c`, `src/common/slurm_opt.c`, and the official
`job_submit_plugins.html` documentation. Revalidate these fields before a Slurm
minor-version upgrade.
