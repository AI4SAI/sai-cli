"""Command-line parser and stable process behavior."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from typing import TYPE_CHECKING, Mapping, Sequence, TextIO
from urllib.parse import urljoin, urlsplit, urlunsplit

from . import __version__
from .errors import AuthenticationError, ConfigError, ContractError, ForbiddenError, NotFoundError, SaiCliError, UnavailableError
from .render import follow_up_argv, follow_up_command, render_json

if TYPE_CHECKING:
    from .auth import DeviceAuthorization, OidcClient, TokenProvider
    from .client import JobQuery
    from .config import Settings
    from .transport import JsonTransport


_UI_INSTALL_MESSAGE = (
    "Terminal UI is not installed. Add the [tui] extra from your reviewed wheel; "
    "with pipx, run pipx install --force 'WHEEL_PATH[tui]' using that wheel's path."
)

_SITE_CONNECTION_NOTE = (
    "Choose --site from sai sites; the paired service resolves missing cluster and native-read connection settings. "
    "Existing protected profiles remain supported."
)


_ALLOCATION_NOTES = (
    "allocation.nodes[].cpu_ids and GPU gres[].indices are Slurm IDs, not Linux CPU or task CUDA IDs. Slurm sockets may represent NUMA groups.",
    "--with-interconnect adds each node's hardware observation or unavailable reason. Match nodes by name. A v1 record expires at expires_at. A v2 review_after marks when a review is due.",
    "For recorded CPU locality, cpu_mapping.slurm_to_linux[slurm_cpu_id] gives the Linux CPU ID; locate it in numa[].linux_cpu_ids. Missing mapping means unknown locality; never sort the mapping or substitute GPU affinity.",
    "Recorded gpus[].index and links[].a/b use Slurm GPU indices. NIC peers and fabric_links describe observed adjacency. Paths and link rates do not measure utilization, available bandwidth or application traffic.",
)


def _operation(parser: argparse.ArgumentParser, *, source: str, scopes: tuple[str, ...] = (),
               effect: str = "read", site: bool = True, site_option: bool | None = None, cluster: bool = False,
               interaction: str = "none", executables: tuple[str, ...] = (),
               requirements: tuple[dict, ...] = (), notes: tuple[str, ...] = (), readback: tuple[str, ...] = ()) -> None:
    parser.set_defaults(_operation={"source": source, "effect": effect, "required_scopes": list(scopes),
        "site_required": site, "site_option": site if site_option is None else site_option, "cluster_option": cluster, "interaction": interaction,
        "native_executables": list(executables), "conditional_requirements": list(requirements),
        "notes": list(notes), "readback": list(readback)})


class _CommandArgumentsError(ConfigError):
    def __init__(self, message: str, *, command: tuple[str, ...], output_format: str) -> None:
        super().__init__(message, recovery_command=(*command, "--help"))
        self.output_format = output_format


class _ArgumentParser(argparse.ArgumentParser):
    def parse_known_args(self, args: Sequence[str] | None = None,
                         namespace: argparse.Namespace | None = None) -> tuple[argparse.Namespace, list[str]]:
        self._error_namespace = argparse.Namespace() if namespace is None else namespace
        self._argument_diagnostic = None
        result = super().parse_known_args(args, self._error_namespace)
        if self._argument_diagnostic is not None:
            self._argument_error(self._argument_diagnostic)
        return result

    def _argument_error(self, message: str) -> None:
        raise _CommandArgumentsError(message, command=tuple(self.prog.split()[1:]),
            output_format=getattr(self._error_namespace, "format", None) or self.get_default("format") or "json")

    def _get_values(self, action: argparse.Action, arg_strings: list[str]):
        try:
            return super()._get_values(action, arg_strings)
        except argparse.ArgumentError:
            if isinstance(action, argparse._SubParsersAction):
                self.error("")
            name = argparse._get_action_name(action)
            expected = "an integer" if action.type is int else "a number" if action.type is float else "a value"
            if action.choices is not None:
                expected = "one of: " + ", ".join(map(str, action.choices))
            # Finish syntax parsing to obtain the leaf's actual output format,
            # then report the failure before any command can execute.
            self._argument_diagnostic = f"{name} expects {expected}."
            default = self.get_default(action.dest)
            return None if default == argparse.SUPPRESS else default

    def error(self, message: str) -> None:
        # Values in argparse diagnostics may be credentials; only registered names are safe.
        required = {argparse._get_action_name(action) for action in self._actions if action.required}
        prefix = "the following arguments are required: "
        names = message.removeprefix(prefix).split(", ")
        if message.startswith(prefix) and all(name in required for name in names):
            self._argument_error("Missing required arguments: " + ", ".join(names) + ".")
        self._argument_error("Invalid command arguments.")


def build_parser(*, parser_class: type[argparse.ArgumentParser] = argparse.ArgumentParser) -> argparse.ArgumentParser:
    parser = parser_class(
        prog="sai",
        description="SAI command-line interface for people and agents",
        epilog="With no command, show the SAI account summary (JSON when redirected). Use sai describe for machine-readable operations.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    _add_connection_arguments(parser)

    commands = parser.add_subparsers(dest="command")
    discovery = commands.add_parser("describe", help="describe implemented commands as offline JSON")
    discovery.add_argument("command_path", nargs="*", help="command words, such as account set-default")
    _add_format_argument(discovery)
    _operation(discovery, source="client", effect="introspection", site=False)

    skill = commands.add_parser("skill", help="read the bundled Agent skill without login")
    skill.add_argument("--format", choices=("json", "markdown"), default="json",
                       help="JSON envelope or installable SKILL.md (default: json)")
    _operation(skill, source="client", effect="introspection", site=False)

    configure = commands.add_parser("configure", help="connect a personal client using a trusted service URL")
    configure.add_argument("service_url", help="trusted SAI service URL")
    _add_connection_arguments(configure, suppress_defaults=True)
    _add_format_argument(configure)
    configure.set_defaults(_connection_options=("config", "profile", "timeout"))
    _operation(configure, source="identity_and_portal", effect="local_file_write", site=False,
               notes=("Reads public connection metadata and OIDC discovery without credentials; creates a new user config without replacing existing profiles.",))

    invitations = commands.add_parser("invitations", help="read and accept your collaboration invitations")
    invitation_commands = invitations.add_subparsers(dest="invitations_command", required=True)
    for name, description in (("list", "list your pending invitations"),
                              ("show", "show invitation terms and current access-task results"),
                              ("accept", "preview one invitation; --apply accepts it")):
        invitation = invitation_commands.add_parser(name, help=description)
        _add_connection_arguments(invitation, suppress_defaults=True)
        _add_format_argument(invitation)
        if name == "list":
            invitation.add_argument("--limit", type=int, default=50, help="page size, 1–100")
            invitation.add_argument("--cursor", help="next cursor returned by the previous page")
        else:
            invitation.add_argument("invitation_id", help="invitation ID returned by invitations list")
        if name == "accept":
            invitation.add_argument("--apply", action="store_true", help="accept the invitation; without this flag, only preview its terms")
        _operation(invitation, source="portal", site=False,
                   scopes=("sai.collaboration.invitations.read",),
                   requirements=({"when": "--apply is supplied", "effect": "business_write",
                                  "scopes": ["sai.collaboration.invitations.accept"]},) if name == "accept" else (),
                   readback=("invitations", "show") if name == "accept" else (),
                   notes=("Recipient-only; read the invitation's site and current terms. No invitation token is accepted.",)
                         + (("Without --apply this command only previews; --apply rereads the v2 terms and accepts their explicit compute permission.",
                             "Acceptance is separate from task completion and current workspace access.",
                             "If next_action is complete_identity_assurance, use verification_url, then show the same invitation; existing processing may already have accepted it. This is not a device-login request.",
                             "The stable invitation ID is the replay key; read it after conflict or an uncertain response. No automatic write retry.",
                             "Active organization membership preserves an existing valid default computing account and selects this organization only when no valid default exists; inspect account defaults separately.",)
                            if name == "accept" else ()))

    projects = commands.add_parser("projects", help="find project members, invite collaborators and enable computing")
    project_commands = projects.add_subparsers(dest="projects_command", required=True)
    for name, help_text in (("list", "find your projects by name or code"),
                            ("members", "find existing project members"),
                            ("member", "inspect a member's current permission and site state"),
                            ("enable-compute", "preview enabling compute for an existing member; --apply submits"),
                            ("invite", "preview inviting an existing account; --apply sends the invitation"),
                            ("invitation", "read a project's sent invitation and access progress"),
                            ("invite-request", "recover the invitation from its original request ID"),
                            ("request", "recover the original acceptance using its request ID"),
                            ("task", "read the existing computing-permission task")):
        command = project_commands.add_parser(name, help=help_text)
        _add_connection_arguments(command, suppress_defaults=True)
        _add_format_argument(command)
        if name in {"members", "member", "enable-compute", "invite"}:
            command.add_argument("project_id", help="project ID from projects list")
        if name in {"member", "enable-compute"}:
            command.add_argument("membership_id", help="membership ID from projects members")
        if name in {"list", "members"}:
            command.add_argument("--limit", type=int, default=50, help="page size, 1–100")
            command.add_argument("--cursor", help="returned next-page cursor")
            if name == "list":
                command.add_argument("--query", default="", help="project name or code text")
            else:
                command.add_argument("--username", help="exact existing member username")
        if name in {"request", "invite-request"}:
            command.add_argument("request_id", help="original request ID")
        if name == "invitation":
            command.add_argument("invitation_id", help="ID returned by the sent invitation")
        if name == "task":
            command.add_argument("task_id", help="task ID from the accepted request")
        if name == "enable-compute":
            command.add_argument("--apply", action="store_true", help="enable computing permission without changing role or validity")
            command.add_argument("--request-id", help="stable UUID for this intent; required with --apply")
        if name == "invite":
            command.add_argument("--username", required=True, help="exact existing SAI username")
            command.add_argument("--role", choices=("read", "write", "admin"), required=True,
                                 help="project file/governance role")
            command.add_argument("--compute", choices=("enabled", "disabled"), required=True,
                                 help="whether the member may use the project's computing account")
            command.add_argument("--member-expires-at", required=True, help="membership end, ISO 8601 with timezone")
            command.add_argument("--member-valid-from", help="membership start, ISO 8601 with timezone; otherwise acceptance")
            command.add_argument("--invitation-hours", type=int, default=72, help="time to accept after sending, 1–720 hours")
            command.add_argument("--apply", action="store_true", help="send the reviewed invitation")
            command.add_argument("--invitee-id", help="exact account ID returned by preview; required with --apply")
            command.add_argument("--request-id", help="one request ID for this invitation; generated by the human preview")
        _operation(command, source="portal", site=name in {"members", "member", "enable-compute", "invite"},
            scopes=("sai.collaboration.members.read",),
            requirements=({"when": "--apply is supplied", "effect": "business_write", "scopes": [
                "sai.collaboration.invitations.write" if name == "invite" else "sai.collaboration.compute.write"]},)
                if name in {"enable-compute", "invite"} else (),
            readback=("projects", "invite-request") if name == "invite" else ("projects", "request") if name == "enable-compute" else (),
            notes=(("Only enables compute for an existing current write/admin project member; file role and validity are preserved. No invitations, file changes or job cancellation.",
                    "Use one UUID per intent. On uncertainty reuse it or read projects request; never create a new key for a retry.",
                    "An accepted request contains original task IDs; projects task reads execution. Effective job admission still depends on the site's existing limits and policy.",) if name == "enable-compute" else (
                    "Preview resolves the exact existing account. Apply keeps its returned invitee ID, all terms and one request ID.",
                    "Membership covers the existing project relationship across its sites. File role and computing permission are separate.",
                    "After an uncertain result read invite-request with the original key, then invitation. Do not create a new key or resend automatically.",
                    "Creation, recipient acceptance and current site access are separate outcomes.",) if name == "invite" else ()))

    sites = commands.add_parser("sites", help="list published site names before choosing --site")
    _add_connection_arguments(sites, suppress_defaults=True)
    sites.add_argument("--limit", type=int, default=50, help="page size, 1–100 (default: 50)")
    sites.add_argument("--cursor", help="next cursor from the previous site page")
    _add_format_argument(sites)
    _operation(sites, source="portal", scopes=("sai.compute.read",), site=False,
               notes=("Published directory only; does not grant access, select a site or discover credential destinations.",))

    for name, description in (
        ("status", "show SAI account, funds and access information"),
        ("tui", "open focused interactive queries; q returns to the shell"),
    ):
        overview = commands.add_parser(name, help=description, description=description)
        _operation(overview, source="mixed" if name == "tui" else "portal",
                   effect="session_write" if name == "tui" else "read",
                   scopes=() if name == "tui" else ("sai.compute.read",),
                   site=name != "tui", site_option=True, cluster=name == "tui", interaction="terminal" if name == "tui" else "none",
                   requirements=({"when": "reading financial fields", "scopes": ["sai.billing.read"]},),
                   notes=("Native views require no OAuth; account and cost views use their batch operation permissions.",
                          "Only an explicit recovery action delegates to auth login; opening the TUI does not start authorization.")
                         if name == "tui" else ("Financial fields require separate billing scope and policy; the overview may omit them.",))
        _add_connection_arguments(overview, suppress_defaults=True)
        overview.add_argument("--account", help="authorized account to view (does not change your submission account)")
        overview.add_argument("--language", choices=("zh-CN", "en-US"), default="zh-CN", help="summary language (default: zh-CN)")
        if name == "status":
            overview.add_argument("--format", choices=("json", "table", "tui"), default="json")
        else:
            overview.add_argument("--view", choices=("jobs", "gpu", "cpu", "quota", "account"),
                                  help="initial query (default: an available local query)")
            overview.set_defaults(format="table")
    account = commands.add_parser("account", help="inspect and manage your SAI computing defaults")
    account_commands = account.add_subparsers(dest="account_command", required=True)
    local_accounts = account_commands.add_parser("local", help="list this Unix user's native Slurm accounts")
    _add_connection_arguments(local_accounts, suppress_defaults=True)
    _add_format_argument(local_accounts)
    _operation(local_accounts, source="native", site=False, executables=("scontrol", "sacctmgr"),
               notes=("Native associations under the current UID; no Portal membership or default-account change.",))
    preview_account = account_commands.add_parser("preview", help="preview which Slurm account a local submission would charge")
    _add_connection_arguments(preview_account, suppress_defaults=True)
    preview_account.add_argument("-A", "--account", help="explicit Slurm account requested for the submission")
    preview_account.add_argument("-D", "--chdir", help="effective submission working directory (default: current directory)")
    _add_format_argument(preview_account)
    _operation(preview_account, source="native", site=False, executables=("scontrol", "sacctmgr"),
               notes=("Preview only; script #SBATCH directives are not inspected, and Slurm associations authorize and record the final job account at submission.",
                      "Precedence: command-line -A/--account, SBATCH_ACCOUNT environment variable, effective working directory, then Slurm default; an unavailable default lookup remains unknown."))
    defaults = account_commands.add_parser("defaults", help="show allowed accounts and site application receipts")
    _add_connection_arguments(defaults, suppress_defaults=True)
    _add_format_argument(defaults)
    defaults.add_argument("--select", help="preview an account name or auto with --format table")
    _operation(defaults, source="portal", scopes=("sai.compute.read",))
    set_default = account_commands.add_parser("set-default", help="change your default account for all active sites")
    _add_connection_arguments(set_default, suppress_defaults=True)
    set_default.add_argument("account_id", help="account ID from account defaults, or auto to clear the explicit choice")
    set_default.add_argument("--if-current", required=True, help="saved account ID last read, or auto when no explicit choice was saved")
    set_default.add_argument("--request-id", required=True, help="unique request key; reuse it only with exactly the same intent")
    _add_format_argument(set_default)
    _operation(set_default, source="portal", effect="business_write", site=False,
               scopes=("sai.compute.defaults.write",), readback=("account", "defaults"),
               notes=("Global preference; accepted does not mean applied at a site.",
                      "Use account defaults choices and default_account_id; auto represents null.",
                      "On an uncertain result, replay the same request-id, account_id and if-current. No automatic write retry.",))
    runs = commands.add_parser("runs", help="read your managed computations and declared outputs")
    run_commands = runs.add_subparsers(dest="runs_command", required=True)
    for command, description in (
        ("workspaces", "list account scopes where you may read your managed computations"),
        ("recent", "read your recorded computations across readable accounts at this site"),
        ("list", "list your managed computations, including completed runs"),
        ("show", "show the recorded state of one managed computation"),
        ("cost", "read the independently authorized final cost of one managed computation"),
        ("stats", "read one bounded native step observation of a managed computation"),
        ("placement", "read registered node locations bound to one current managed computation"),
        ("logs", "read a bounded page of a managed run's stdout or stderr"),
        ("files", "list current files in a managed run's declared outputs"),
        ("read", "read a bounded text section from one authorized output file"),
        ("download", "save one complete authorized output file without overwriting"),
    ):
        run_parser = run_commands.add_parser(command, help=description)
        _add_connection_arguments(run_parser, suppress_defaults=True)
        if command != "recent":
            run_parser.add_argument("--workspace-key", required=command != "workspaces", help="authorized read scope: personal:<id>, org:<id>, or project:<id>")
        if command not in {"list", "workspaces", "recent"}:
            run_parser.add_argument("run_ref", help="managed run reference returned by runs list")
        if command in {"workspaces", "list", "recent", "files"}:
            run_parser.add_argument("--limit", type=int, default=100 if command == "files" else 50,
                                    help="maximum rows in one page (1-100)")
        if command in {"workspaces", "list", "recent", "logs", "files", "read"}:
            run_parser.add_argument("--cursor", help="next cursor returned by the previous page")
        if command in {"read", "download"}:
            run_parser.add_argument("--artifact-ref", required=True, help="file reference returned by runs files")
            run_parser.add_argument("--artifact-cursor", help="request cursor of the selected file list page")
        if command == "download":
            run_parser.add_argument("--output", required=True, help="new local file path; existing files are never replaced")
        if command == "logs":
            run_parser.add_argument("--stream", choices=("stdout", "stderr"), default="stdout")
            run_parser.add_argument("--max-bytes", type=int, default=65536, help="maximum log bytes (1-65536)")
        _add_format_argument(run_parser)
        _operation(run_parser, source="portal", scopes=("sai.billing.read" if command == "cost" else "sai.compute.read",),
                   effect="local_file_write" if command == "download" else "read",
                   notes=(("Current file READ is checked independently of task visibility.",) if command in {"logs", "files", "read", "download"} else ())
                         + (("Creates --output; existing files are never overwritten.",) if command == "download" else ()))
    jobs = commands.add_parser("jobs", help="read authorized scheduler jobs")
    job_commands = jobs.add_subparsers(dest="jobs_command", required=True)

    local_parser = job_commands.add_parser("local", help="query this host's Slurm directly, without Portal login")
    local_parser.add_argument("--timeout", type=float, default=argparse.SUPPRESS,
                              help="native query deadline in seconds (default: 60 for the queue, 10 for other reads)")
    _add_local_job_arguments(local_parser)
    local_parser.add_argument("--job-id", help="inspect one native job allocation, including CPU/GPU IDs")
    local_parser.add_argument("--with-interconnect", action="store_true",
                              help="include recorded CPU/GPU/fabric connections; requires --job-id")
    local_parser.add_argument("--details", action="store_true", help="expand human hardware output; requires --job-id")
    _add_format_argument(local_parser)
    _operation(local_parser, source="native", site=False, executables=(),
               requirements=({"when": "listing jobs without --job-id", "executables": ["squeue"]},
                             {"when": "--job-id", "executables": ["scontrol"]},
                             {"when": "--job-id returns an empty job response", "executables": ["squeue"]},
                             {"when": "--job-id has allocated nodes", "executables": ["sinfo"]},
                             {"when": "--with-interconnect or --details", "parameters": ["job_id"]},
                             {"when": "--with-subaccounts", "executables": ["scontrol", "sacctmgr"], "parameters": ["accounts"]}),
               notes=("Current Unix/native authority; unfiltered reads select the current user.",
                      "--job-id selects one job or array task and cannot be combined with queue filters. --details changes human output only.",
                      "--with-interconnect joins only root-published /opt/sai/runtime topology records; missing records remain unknown.") + _ALLOCATION_NOTES)

    list_parser = job_commands.add_parser("list", help="list jobs in an authorized scope")
    _add_connection_arguments(list_parser, suppress_defaults=True)
    _add_job_scope_arguments(list_parser)
    list_parser.add_argument("--partition", help="partition narrowing filter")
    list_parser.add_argument("--limit", type=int, default=100, help="maximum jobs (1-500)")
    _add_format_argument(list_parser)
    _operation(list_parser, source="configured_site_read", scopes=("sai.compute.read",), cluster=True)

    for command, description in (
        ("show", "show one authorized job"),
        ("allocation", "show a job's allocation snapshot from the site gateway"),
        ("placement", "show operator-recorded locations for a job's allocated nodes"),
    ):
        detail_parser = job_commands.add_parser(command, help=description)
        _add_connection_arguments(detail_parser, suppress_defaults=True)
        detail_parser.add_argument("job_id", help="job identifier, including an array task suffix")
        if command == "allocation":
            detail_parser.add_argument("--with-interconnect", action="store_true", help="include recorded hardware connections")
        _add_job_scope_arguments(detail_parser)
        _add_format_argument(detail_parser)
        _operation(detail_parser, source="configured_site_read" if command == "show" else "site_gateway",
                   scopes=("sai.compute.read",), cluster=True,
                   notes=((_SITE_CONNECTION_NOTE,) if command != "show" else ())
                         + (("Requires separately enabled site placement disclosure.",) if command == "placement" else ())
                         + (_ALLOCATION_NOTES if command == "allocation" else ()))

    cost_parser = job_commands.add_parser("cost", help="show non-final running job cost estimates")
    from .running_estimates import ESTIMATE_SORT_FIELDS
    cost_selection = cost_parser.add_mutually_exclusive_group()
    cost_selection.add_argument("job_id", nargs="?", help="native job detail with estimate (also needs sai.compute.read)")
    cost_selection.add_argument("--job-id", dest="billing_job_id", help="select an exact job or array task from the billing snapshot")
    cost_selection.add_argument("--sort", choices=tuple(ESTIMATE_SORT_FIELDS), help="sort the complete snapshot, highest first; missing values last")
    _add_connection_arguments(cost_parser, suppress_defaults=True)
    _add_job_scope_arguments(cost_parser)
    cost_parser.add_argument("--partition", help="partition narrowing filter")
    _add_format_argument(cost_parser)
    from .job_observations import JOB_SELECTOR_RE
    _operation(cost_parser, source="portal", scopes=("sai.billing.read",), cluster=True,
               requirements=({"when": "a positional JOB_ID selects native scheduler detail", "positional": "job_id",
                              "pattern": JOB_SELECTOR_RE.pattern, "scopes": ["sai.compute.read"]},),
               notes=("The billing snapshot supports --sort and --job-id. Values are non-final estimates.",))

    from .job_observation_cli import observation_parsers
    for command_parser in observation_parsers(job_commands):
        _add_connection_arguments(command_parser, suppress_defaults=True)
        _add_account_scope_arguments(command_parser)
        _add_format_argument(command_parser)
        _operation(command_parser, source="portal", scopes=("sai.compute.read",), cluster=True,
                   notes=("Read one authorized scheduler job through the Portal resource API.",))

    charges_parser = job_commands.add_parser("charges", help="read settled job charges from Portal")
    charges_parser.set_defaults(_portal_job_read=_read_charge_command)
    charges_parser.add_argument("job_key", nargs="?", help="exact record key returned by the list")
    _add_connection_arguments(charges_parser, suppress_defaults=True)
    _add_account_scope_arguments(charges_parser)
    charges_parser.add_argument("--job-id", help="narrow the list by scheduler ID; several historical executions may match")
    charges_parser.add_argument("--start-date", help="first settlement date, YYYY-MM-DD in the site's billing timezone")
    charges_parser.add_argument("--end-date", help="last settlement date, YYYY-MM-DD in the site's billing timezone")
    charges_parser.add_argument("--limit", type=int, help="page size, 1–100 (default: 20)")
    charges_parser.add_argument("--cursor", help="next cursor from the same financial query")
    _add_format_argument(charges_parser)
    _operation(charges_parser, source="portal", scopes=("sai.billing.read",),
               notes=("Final charges from canonical billing records; no site capability or native tools.",
                      "Self is the actor's own charged work; exact record keys distinguish reused scheduler IDs.",))

    resources = commands.add_parser("resources", help="query native resources or published specifications")
    resource_commands = resources.add_subparsers(dest="resources_command", required=True)
    native_resources = resource_commands.add_parser("local", help="query local Slurm GPU/CPU resources without Portal login")
    native_resources.add_argument("partition_name", nargs="?", help="native partition name")
    native_resources.add_argument("-p", "--partition", help="native partition narrowing filter")
    native_resources.add_argument("-n", "--node", help="native node/hostlist narrowing filter")
    native_resources.add_argument("--with-interconnect", action="store_true",
                                  help="include the published hardware record for one exact --node")
    native_resources.add_argument("--kind", choices=("all", "gpu", "cpu"), default="all",
                                  help="GPU GRES nodes, nodes without GPU GRES, or both")
    native_resources.add_argument("--details", action="store_true", help="include node details in human output (implicit with a partition)")
    native_resources.add_argument("--timeout", type=float, default=argparse.SUPPRESS,
                                  help="native query deadline in seconds (default: 10)")
    _add_format_argument(native_resources)
    _operation(native_resources, source="native", site=False, executables=("sinfo",),
               requirements=({"when": "--with-interconnect", "parameters": ["node"], "executables": ["scontrol"]},),
               notes=("Scheduler allocation and reported capacity, not measured utilization.",))
    catalog_parser = resource_commands.add_parser("catalog", help="show compute and storage specifications and prices")
    _add_connection_arguments(catalog_parser, suppress_defaults=True)
    _add_format_argument(catalog_parser)
    _operation(catalog_parser, source="portal", scopes=("sai.compute.read",),
               notes=("Published specifications and prices; does not grant access or report live capacity.",))

    storage = commands.add_parser("storage", help="read authorized storage observations")
    storage_commands = storage.add_subparsers(dest="storage_command", required=True)
    directories = storage_commands.add_parser("directories", help="list your authorized directory roots")
    _add_connection_arguments(directories, suppress_defaults=True)
    directories.add_argument("--limit", type=int, default=50, help="maximum rows in one page (1-100)")
    directories.add_argument("--cursor", help="next cursor returned by the previous page")
    directories.add_argument("--example", choices=("conda",),
                             help="show a shared read-only Conda workflow for your authorized organization share (--format table)")
    _add_format_argument(directories)
    _operation(directories, source="portal", scopes=("sai.ssh.mounts.read",),
               notes=("Directory metadata and current permissions; actions do not establish funding or execution readiness.",
                      "Use --example conda --format table to render a versioned read-only Conda workflow (with conda create --copy) for authorized org_share roots while keeping caches and writable files in personal storage."))
    local_quota = storage_commands.add_parser("local-quota", help="read this path's native Lustre project quota without Portal login")
    local_quota.add_argument("path", nargs="?", default=".", help="local file or directory (default: current directory)")
    local_quota.add_argument("--timeout", type=float, default=argparse.SUPPRESS, help="native read deadline in seconds (default: 10)")
    _add_format_argument(local_quota)
    _operation(local_quota, source="native", site=False, executables=("lfs",),
               notes=("Current Unix permissions and Lustre project quota; paths are not workspace IDs.",))
    for command, help_text in (
        ("workspaces", "list workspaces where you may read storage observations"),
        ("quota-summary", "show sampled storage quota and usage"),
        ("native-quota", "read authorized Lustre quota subjects on demand"),
    ):
        quota_parser = storage_commands.add_parser(command, help=help_text)
        _add_connection_arguments(quota_parser, suppress_defaults=True)
        quota_parser.add_argument("--workspace-key", required=command != "workspaces", help="workspace key, such as personal:<id>")
        if command == "workspaces":
            quota_parser.add_argument("--limit", type=int, default=50, help="maximum rows in one page (1-100)")
            quota_parser.add_argument("--cursor", help="next cursor returned by the previous page")
        _add_format_argument(quota_parser)
        _operation(quota_parser, source="site_gateway" if command == "native-quota" else "portal", scopes=("sai.storage.read",),
                   notes=((_SITE_CONNECTION_NOTE, "Quota uses its separate storage.quota.read capability; no cluster argument.")
                          if command == "native-quota" else ()))

    auth = commands.add_parser("auth", help="manage the SAI CLI device session")
    auth_commands = auth.add_subparsers(dest="auth_command", required=True)
    login_parser = auth_commands.add_parser(
        "login",
        help="authorize this user account once in a browser",
    )
    _add_connection_arguments(login_parser, suppress_defaults=True)
    login_parser.add_argument(
        "--no-wait",
        action="store_true",
        help="start device authorization and return; resume with --resume",
    )
    login_parser.add_argument(
        "--resume",
        action="store_true",
        help="resume the protected pending device authorization",
    )
    login_parser.add_argument("--for", dest="authorization_path", nargs="+", metavar="COMMAND",
                              help="authorize a command or group, for example: --for invitations")
    _add_format_argument(login_parser)
    _operation(login_parser, source="identity", effect="session_write", site=False, site_option=True, interaction="browser_consent",
               notes=("--for adds the installed command/group and its readback permissions to this device login; the profile is unchanged.",
                      "Current granted scopes are retained; browser consent is required. No operation runs as part of login.",
                      "Use --resume alone to resume the saved permission request.",
                      "--no-wait and --resume are mutually exclusive. Credentials are stored privately, never supplied as argv.",))

    status_parser = auth_commands.add_parser(
        "status",
        help="show the current CLI device session and account verification status",
    )
    _add_connection_arguments(status_parser, suppress_defaults=True)
    _add_format_argument(status_parser)
    _operation(status_parser, source="identity_and_portal", site=False, site_option=True)

    logout_parser = auth_commands.add_parser(
        "logout",
        help="revoke the current CLI device session",
    )
    _add_connection_arguments(logout_parser, suppress_defaults=True)
    _add_format_argument(logout_parser)
    _operation(logout_parser, source="identity", effect="session_write", site=False, site_option=True,
               notes=("Clears local credentials and attempts server revocation; inspect the revoked result, especially after a network failure.",))

    from .migrate_cli import register_migrate_command
    register_migrate_command(commands, _operation, _add_format_argument)

    from .discovery import configure_help
    configure_help(parser)
    return parser


def _add_connection_arguments(parser: argparse.ArgumentParser, *, suppress_defaults: bool = False) -> None:
    default = argparse.SUPPRESS if suppress_defaults else None
    parser.add_argument("--config", default=default, help="TOML configuration path")
    parser.add_argument("--profile", default=default, help="configuration profile")
    parser.add_argument("--base-url", default=default, help="SAI API base URL")
    parser.add_argument("--site", default=default, help="SAI site identifier")
    parser.add_argument("--cluster", default=default, help="optional cluster identifier")
    parser.add_argument("--timeout", type=float, default=default, help="API timeout in seconds")
    parser.add_argument("--cache", default=default, help="short-lived token cache path")
    parser.add_argument(
        "--no-cache",
        action="store_true",
        default=default if suppress_defaults else False,
        help="do not read or write the token cache",
    )
    parser.add_argument(
        "--allow-insecure-http",
        action="store_true",
        default=default,
        help="allow plain HTTP for development",
    )


def _add_local_job_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("-A", "--account", "--accounts", dest="accounts", help="native Slurm account(s), comma-separated")
    parser.add_argument("--with-subaccounts", action="store_true", help="include native descendants of one -A account")
    parser.add_argument("-u", "--user", "--users", dest="users", help="native user(s); '*' selects all native-visible users")
    parser.add_argument("-p", "--partition", help="native partition(s)")
    parser.add_argument("-q", "--qos", help="native QOS name(s)")
    parser.add_argument("-t", "--states", "--status", dest="states", help="native states, such as R,PD")
    parser.add_argument("--limit", type=int, default=None, help="maximum returned rows; JSON reports has_more when limited")


def _add_job_scope_arguments(parser: argparse.ArgumentParser) -> None:
    _add_account_scope_arguments(parser)
    parser.add_argument("--states", help="comma-separated state narrowing filter")


def _add_account_scope_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--scope",
        choices=("self", "personal-account", "org-account", "project-account"),
        help="authorized visibility scope (default: workspace kind, or self without a workspace)",
    )
    selector = parser.add_mutually_exclusive_group()
    selector.add_argument("--account", help="Portal compute account name")
    selector.add_argument("--account-id", help="Portal compute account ID")
    selector.add_argument("--workspace-key", help="compute read scope: personal:<id>, org:<id>, or project:<id>")


def _add_format_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--format",
        choices=("json", "table"),
        default="json",
        help="output format (default: json)",
    )


def _build_transport(settings: Settings) -> JsonTransport:
    from .transport import JsonTransport
    return JsonTransport(
        base_url=settings.base_url,
        timeout_seconds=settings.timeout_seconds,
        allow_insecure_http=settings.allow_insecure_http,
    )


def _build_oidc_client(settings: Settings) -> OidcClient | None:
    from .auth import OidcClient
    from .transport import JsonTransport
    issuer = (settings.identity_issuer or "").strip()
    if not issuer:
        return None
    try:
        parsed = urlsplit(issuer)
    except ValueError as exc:
        raise ContractError("the SAI Identity issuer is invalid") from exc
    if (
        parsed.scheme not in {"https", "http"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ContractError("the SAI Identity issuer is invalid")
    origin = urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))
    identity_transport = JsonTransport(
        base_url=origin,
        timeout_seconds=settings.timeout_seconds,
        allow_insecure_http=settings.allow_insecure_http,
    )
    return OidcClient(
        transport=identity_transport,
        issuer_url=issuer.rstrip("/"),
        client_id=settings.oidc_client_id,
        scope=settings.oidc_scope,
        resource=settings.oidc_resource,
    )


def _auth_result_output(
    payload: Mapping[str, object],
    *,
    output_format: str,
    output: TextIO,
) -> None:
    if output_format == "json":
        output.write(render_json(dict(payload), indent=None))
        return
    from .managed_runs import terminal_log
    for key, value in payload.items():
        if key == "resume_argv":
            continue
        output.write(terminal_log(f"{key}: {value}") + "\n")


def _poll_device_authorization(
    *,
    provider: TokenProvider,
    oidc_client: OidcClient,
    authorization: DeviceAuthorization | None,
    device_code: str,
    interval_seconds: int,
    output: TextIO,
) -> dict[str, object]:
    from .oidc import OidcPending, OidcSlowDown

    now = int(provider.clock())
    deadline = authorization.expires_at if authorization is not None else now + 600
    interval = max(1, min(30, int(interval_seconds)))
    while now < deadline:
        try:
            result = oidc_client.poll_device_token(device_code=device_code, now=now)
        except OidcPending:
            result = None
        except OidcSlowDown:
            interval = min(30, interval + 5)
            result = None
        if result is not None:
            try:
                provider.install_device_tokens(result)
            finally:
                provider.clear_pending_device_code(device_code=device_code)
            return {
                "ok": True,
                "authenticated": True,
                "subject": result.subject,
                "device_id": result.device_id,
                "expires_at": result.access_expires_at,
                "refresh_expires_at": result.refresh_expires_at,
                "scopes": (provider.device_scope() or "").split(),
            }
        if authorization is None:
            deadline = min(deadline, now + 600)
        remaining = deadline - now
        if remaining <= 0:
            break
        output.write("等待浏览器确认 CLI 登录...\n")
        output.flush()
        time.sleep(min(interval, remaining))
        now = int(provider.clock())
    raise AuthenticationError(
        "device authorization expired",
        code="credentials_unavailable",
        recovery_command=("auth", "login"),
    )


def _handle_auth_command(
    args: argparse.Namespace,
    *,
    oidc_client: OidcClient | None,
    provider: TokenProvider,
    output: TextIO,
    errors: TextIO,
    authorization_scopes: tuple[str, ...] = (),
) -> int:
    from .auth import DeviceAuthorization
    from .render import render_account_status

    output_format = getattr(args, "format", "json")
    if args.auth_command == "login":
        if oidc_client is None:
            raise AuthenticationError(
                "SAI Identity issuer is not configured; set identity_issuer in the profile",
                code="credentials_unavailable",
            )
        if args.no_wait and args.resume:
            raise ContractError("use either --no-wait or --resume")
        authorization: DeviceAuthorization | None = None
        if args.resume:
            pending = provider.resume_device_authorization()
            if not pending:
                raise AuthenticationError(
                    "no pending device authorization",
                    code="credentials_unavailable",
                    recovery_command=("auth", "login"),
                )
            device_code, expires_at = pending
            authorization = DeviceAuthorization(
                device_code=device_code,
                user_code="",
                verification_url="",
                expires_at=expires_at,
                interval_seconds=5,
            )
        else:
            authorization = provider.start_device_authorization(scopes=authorization_scopes)
            errors.write(
                "请在浏览器打开以下地址，并确认显示的设备码：\n"
                f"{authorization.verification_url}\n"
                f"设备码：{authorization.user_code}\n"
            )
        if args.no_wait:
            return_value = {
                "ok": True,
                "status": "pending",
                "verification_url": authorization.verification_url,
                "user_code": authorization.user_code,
                "expires_at": authorization.expires_at,
                "interval_seconds": authorization.interval_seconds,
                "resume": follow_up_command(args, "auth", "login", "--resume"),
                "resume_argv": list(follow_up_argv(args, "auth", "login", "--resume")),
                "requested_scopes": oidc_client.scope.split(),
            }
            _auth_result_output(return_value, output_format=output_format, output=output)
            return 0
        result = _poll_device_authorization(
            provider=provider,
            oidc_client=oidc_client,
            authorization=authorization,
            device_code=authorization.device_code,
            interval_seconds=authorization.interval_seconds,
            output=errors,
        )
        _auth_result_output(result, output_format=output_format, output=output)
        return 0

    if args.auth_command == "status":
        from .client import PortalClient
        from .contracts import ACCOUNT_VERIFICATION_PATH

        lease = provider.get()
        if oidc_client is None:
            if output_format == "table":
                output.write("凭据已读取，当前连接不支持账号认证状态查询。\n"
                             f"认证入口：{urljoin(provider.transport.base_url, ACCOUNT_VERIFICATION_PATH)}\n")
                return 0
            _auth_result_output(
                {
                    "ok": True,
                    "authenticated": True,
                    "source": lease.source,
                    "access_expires_at": lease.expires_at,
                    "refresh_expires_at": None,
                },
                output_format=output_format,
                output=output,
            )
            return 0
        refresh = provider.device_refresh()
        granted_scope = provider.device_scope() if lease.source != "environment" else None
        safe = {
            "ok": True,
            "authenticated": True,
            "source": lease.source,
            "issuer": oidc_client.issuer_url,
            "client_id": oidc_client.client_id,
            "access_expires_at": lease.expires_at,
            "refresh_expires_at": refresh[1] if refresh else None,
            "scopes": granted_scope.split() if granted_scope is not None else None,
        }
        account = PortalClient(transport=provider.transport, token_provider=provider).account_status(lease=lease)
        if output_format == "json":
            safe["account"] = account.as_dict()
            _auth_result_output(safe, output_format=output_format, output=output)
        else:
            output.write(render_account_status(account))
        return 0

    if args.auth_command == "logout":
        server_revoked = provider.revoke_device()
        _auth_result_output(
            {"ok": True, "revoked": server_revoked, "local_cleared": True},
            output_format=output_format,
            output=output,
        )
        return 0

    raise ContractError("the selected auth command is not implemented")


def _job_query(args: argparse.Namespace, *, settings: Settings) -> JobQuery:
    from .client import JobQuery, clean_states
    from .managed_runs import clean_tasks_workspace
    workspace = clean_tasks_workspace(args.workspace_key) if args.workspace_key is not None else None
    return JobQuery(
        site_id=settings.site_id,
        scope=args.scope or (workspace.split(":", 1)[0] + "-account" if workspace is not None else "self"),
        cluster_id=getattr(args, "cluster", None) or settings.cluster_id,
        account_name=args.account,
        account_id=args.account_id,
        states=clean_states(getattr(args, "states", None)),
        partition=getattr(args, "partition", None),
        limit=getattr(args, "limit", 100),
        workspace_key=workspace,
    )


def _read_charge_command(args, *, client, settings, site_label) -> str:
    from .client import JobQuery
    from .managed_runs import clean_tasks_workspace
    from .job_charges import render_job_charges
    if args.cluster is not None:
        raise ConfigError("settled charges use the recorded site; --cluster is not supported")
    if args.job_key is not None and args.limit is not None:
        raise ConfigError("an exact charge key does not accept --limit")
    workspace = clean_tasks_workspace(args.workspace_key) if args.workspace_key is not None else None
    query = JobQuery(site_id=settings.site_id,
        scope=args.scope or (workspace.split(":", 1)[0] + "-account" if workspace else "self"),
        account_name=args.account, account_id=args.account_id, workspace_key=workspace,
        limit=args.limit if args.limit is not None else 20)
    result = client.job_charges(query, job_key=args.job_key, job_id=args.job_id,
        start_date=args.start_date, end_date=args.end_date, cursor=args.cursor)
    return render_json(result.as_dict()) if args.format == "json" else render_job_charges(
        result, detail=args.job_key is not None, site_label=site_label() if args.job_key is None else None)


def _emit_error(error: SaiCliError, *, output_format: str, stderr: TextIO) -> None:
    if output_format == "json":
        stderr.write(render_json(error.as_dict(), indent=None))
        return
    from .managed_runs import terminal_log
    suffix = f" (request {error.request_id})" if error.request_id else ""
    status = f"HTTP {error.http_status} " if error.http_status is not None else ""
    stderr.write(terminal_log(f"ERROR [{error.code}]: {status}{error.message}{suffix}") + "\n")


def _load_ui_console() -> type:
    try:
        from rich.console import Console
    except ModuleNotFoundError as exc:
        if exc.name != "rich":
            raise
        raise ConfigError(_UI_INSTALL_MESSAGE) from None
    return Console


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    output = sys.stdout if stdout is None else stdout
    errors = sys.stderr if stderr is None else stderr
    parser = build_parser(parser_class=_ArgumentParser)
    arguments = list(argv) if argv is not None else sys.argv[1:]
    namespace = argparse.Namespace()
    try:
        args = parser.parse_args(arguments, namespace=namespace)
    except _CommandArgumentsError as exc:
        if exc.recovery_command == ("--help",) and getattr(namespace, "command", None):
            path = [namespace.command]
            subcommand = getattr(namespace, namespace.command + "_command", None)
            if subcommand:
                path.append(subcommand)
            exc.recovery_command = (*path, "--help")
        from .render import prepare_error_recovery
        prepare_error_recovery(exc, None)
        _emit_error(exc, output_format=exc.output_format, stderr=errors)
        return exc.exit_code
    if args.command is None:
        args.command = "status"
        args.format = "table" if output.isatty() else "json"
        args.account = None
        args.language = "zh-CN"
    output_format = getattr(args, "format", "json")
    env = os.environ if environ is None else environ
    settings = None

    try:
        if args.command == "describe":
            from .discovery import describe, render_description
            result = describe(parser, args.command_path)
            output.write(render_json(result) if output_format == "json" else render_description(result))
            return 0
        if args.command == "skill":
            from .agent_skill import bundled_skill
            result = bundled_skill()
            output.write(render_json(result) if output_format == "json" else result["content"])
            return 0
        if args.command == "migrate":
            from .migrate_cli import handle_migrate_command
            return handle_migrate_command(args, output=output, errors=errors)
        if args.command == "configure":
            from .setup import configure, render_configured
            from .discovery import authorization_scopes
            result = configure(args, env, scope=" ".join(("openid", "offline_access", *authorization_scopes(parser, ["sites"]))))
            output.write(render_json(result) if output_format == "json" else render_configured(result))
            return 0
        if args.command == "tui":
            if not output.isatty() or not sys.stdin.isatty():
                raise ConfigError("sai tui needs an interactive terminal; use sai status for one-shot output")
            try:
                from .tui import QueryApp
            except ModuleNotFoundError as exc:
                if exc.name not in {"textual", "rich"}:
                    raise
                raise ConfigError(_UI_INSTALL_MESSAGE) from None
            from .tui_queries import Queries
            QueryApp(Queries(args, env), language=args.language, initial=args.view).run()
            return 0
        if args.command == "account" and args.account_command == "local":
            from .local_accounts import read_local_accounts
            result = read_local_accounts(args, environ=env)
            output.write(render_json(result.as_dict()) if output_format == "json" else
                         "Account\n" + "\n".join(result.values["accounts"]) + "\n")
            return 0
        if args.command == "account" and args.account_command == "preview":
            from .local_accounts import read_submission_account_preview, render_submission_account_preview
            result = read_submission_account_preview(args, environ=env)
            output.write(render_json(result.as_dict(), ensure_ascii=True) if output_format == "json" else
                         render_submission_account_preview(result))
            return 0
        if args.command == "storage" and args.storage_command == "local-quota":
            from .local_quota import read_local_quota, render_local_quota
            result = read_local_quota(args, environ=env)
            width = shutil.get_terminal_size().columns if output.isatty() else 120
            output.write(render_json(result.as_dict(), ensure_ascii=True) if output_format == "json" else render_local_quota(result, width=width))
            return 0
        if args.command == "resources" and args.resources_command == "local":
            from .local_resources import read_local_resources
            result = read_local_resources(args, environ=env)
            if output_format == "json":
                output.write(render_json(result.as_dict()))
            else:
                _load_ui_console()
                from .native_resource_view import render_local_resources
                width = shutil.get_terminal_size().columns if output.isatty() else 120
                details = args.details or args.partition_name is not None or args.partition is not None
                color = output.isatty() and "NO_COLOR" not in env and env.get("TERM") != "dumb"
                output.write(render_local_resources(result, details=details, width=width, color=color))
            return 0
        if args.command == "jobs" and args.jobs_command == "local":
            if args.job_id is None and (args.with_interconnect or args.details):
                raise ConfigError("--with-interconnect and --details require --job-id")
            if args.job_id is not None:
                from .native_topology import read_local_job_topology
                result = read_local_job_topology(args, environ=env, stderr=errors)
                if output_format == "json":
                    output.write(render_json(result.as_dict()))
                else:
                    _load_ui_console()
                    from .allocation_view import render_allocation
                    output.write(render_allocation(result.as_dict(), width=shutil.get_terminal_size().columns if output.isatty() else 100,
                        color=output.isatty() and "NO_COLOR" not in env and env.get("TERM") != "dumb", expanded=args.details))
            else:
                from .local_jobs import read_local_jobs, render_local_jobs
                result = read_local_jobs(args, environ=env, stderr=errors)
                output.write(render_json(result.as_dict()) if output_format == "json" else render_local_jobs(result))
            return 0
        from .auth import TokenProvider
        from .config import resolve_settings

        requested_scopes: tuple[str, ...] = ()
        if args.command == "account" and args.account_command == "defaults" and args.select is not None and output_format != "table":
            raise ConfigError("--select previews a named account change; use --format table")
        if args.command == "storage" and args.storage_command == "directories" and args.example is not None and output_format != "table":
            raise ConfigError("--example renders human usage guidance; use --format table")
        if args.command == "auth" and args.auth_command == "login" and args.authorization_path:
            from .discovery import authorization_scopes
            if args.resume:
                raise ConfigError("--resume continues the saved permission request; omit --for")
            if env.get("SAI_TOKEN"):
                raise ConfigError("Unset SAI_TOKEN before authorizing this device login.")
            requested_scopes = authorization_scopes(parser, args.authorization_path)
        settings = resolve_settings(
            args, env,
            require_site=not (args.command in {"auth", "sites", "invitations"} or
                              args.command == "projects" and args.projects_command in {"list", "request", "task", "invitation", "invite-request"} or
                              args.command == "account" and args.account_command == "set-default"),
        )
        transport = _build_transport(settings)
        oidc_client = _build_oidc_client(settings)
        provider = TokenProvider(
            settings=settings,
            transport=transport,
            environ=env,
            oidc_client=oidc_client,
        )
        if args.command == "auth":
            return _handle_auth_command(
                args,
                oidc_client=oidc_client,
                provider=provider,
                output=output,
                errors=errors,
                authorization_scopes=requested_scopes,
            )
        from .capability import CapabilityProvider
        from .client import PortalClient
        from .transport import JsonTransport

        portal_job_read = getattr(args, "_portal_job_read", None)
        native_jobs = args.command == "jobs" and portal_job_read is None
        native_quota = args.command == "storage" and args.storage_command == "native-quota"
        metadata = None
        if settings.require_site_capability and (native_jobs or native_quota):
            if native_jobs:
                _job_query(args, settings=settings).validated(detail=args.jobs_command in {"show", "allocation", "placement"})
            else:
                from .storage_summary import clean_workspace_key
                clean_workspace_key(args.workspace_key)
            gateway = native_quota or args.jobs_command != "cost" and (
                args.jobs_command in {"allocation", "placement"} or not settings.fixed_site_connection)
            if (native_jobs and settings.cluster_id is None) or (gateway and settings.site_read_base_url is None):
                from .sites import resolve_site_settings
                metadata = PortalClient(transport=transport, token_provider=provider).site_connection(settings.site_id)
                settings = resolve_site_settings(settings, metadata, gateway=gateway)

        capability_provider = (
            CapabilityProvider(
                settings=settings,
                portal_transport=transport,
            )
            if settings.require_site_capability
            else None
        )
        client = PortalClient(
            transport=transport,
            token_provider=provider,
            capability_provider=capability_provider,
            site_transport=(
                JsonTransport(base_url=settings.site_read_base_url, timeout_seconds=settings.timeout_seconds)
                if settings.site_read_base_url else None
            ),
        )

        def site_label() -> str | None:
            nonlocal metadata
            if metadata is None:
                try:
                    metadata = client.site_connection(settings.site_id)
                except (NotFoundError, UnavailableError) as exc:
                    # Historical data can outlive a published connection.
                    if exc.code not in {'site_connection_not_found', 'site_connection_unavailable'}:
                        raise
                    return None
            return metadata.values.get("display_name")

        login_account = env.get("_SAI_LOGIN_ACCOUNT") if settings.managed_login_node else None
        if args.command == "projects":
            from .project_compute import render_project_compute
            action = args.projects_command
            if args.cluster is not None or action in {"list", "request", "task", "invitation", "invite-request"} and args.site is not None:
                raise ConfigError("this project operation does not accept the supplied site/cluster selector")
            if action in {"invite", "invitation", "invite-request"}:
                from .project_invitation import render_project_invitation
                if action == "invite":
                    result = client.invite_project_member(args.project_id, site_id=settings.site_id,
                        username=args.username, role=args.role, compute_enabled=args.compute == "enabled",
                        member_expires_at=args.member_expires_at, member_valid_from=args.member_valid_from,
                        invitation_hours=args.invitation_hours, apply=args.apply,
                        invitee_id=args.invitee_id, key=args.request_id)
                elif action == "invitation":
                    result = client.project_invitation(args.invitation_id)
                else:
                    result = client.project_invitation_request(args.request_id)
                output.write(render_json(result.as_dict()) if output_format == "json" else render_project_invitation(result, args=args))
                return 0
            if action == "list":
                result = client.projects(limit=args.limit, cursor=args.cursor, query=args.query)
            elif action == "members":
                result = client.project_members(args.project_id, site_id=settings.site_id,
                    limit=args.limit, cursor=args.cursor, username=args.username)
            elif action == "request":
                result = client.project_compute_request(args.request_id)
            elif action == "task":
                result = client.project_compute_task(args.task_id)
            elif action == "enable-compute" and args.apply:
                if not args.request_id:
                    raise ConfigError("--apply requires one --request-id for this intent; keep the same ID when retrying")
                result = client.enable_project_compute(args.project_id, args.membership_id,
                    site_id=settings.site_id, key=args.request_id)
            else:
                result = client.project_member(args.project_id, args.membership_id, site_id=settings.site_id)
            output.write(render_json(result.as_dict()) if output_format == "json" else render_project_compute(result, args=args))
            return 0
        if args.command == "invitations":
            from .invitations import render_invitations
            if args.site is not None or args.cluster is not None:
                raise ConfigError("invitations fix their own site; --site and --cluster are not selectors")
            result = (client.invitations(limit=args.limit, cursor=args.cursor) if args.invitations_command == "list"
                      else client.invitation(args.invitation_id, accept=args.invitations_command == "accept" and args.apply))
            output.write(render_json(result.as_dict()) if output_format == "json" else render_invitations(result, args=args))
            return 0
        if args.command == "sites":
            from .sites import render_sites
            if args.site is not None or args.cluster is not None:
                raise ConfigError("sites lists the published directory; --site and --cluster are not filters")
            result = client.sites(limit=args.limit, cursor=args.cursor)
            output.write(render_json(result.as_dict()) if output_format == "json" else render_sites(result, args=args))
            return 0
        if args.command == "account":
            from .default_account import render_default_account
            if args.cluster is not None:
                raise ConfigError("account defaults do not accept --cluster")
            if args.account_command == "defaults":
                result = client.account_defaults(settings.site_id)
            else:
                if args.site is not None:
                    raise ConfigError("set-default changes the global preference; it does not accept --site")
                result = client.set_default_account(
                    None if args.account_id == "auto" else args.account_id,
                    expected_account_id=None if args.if_current == "auto" else args.if_current,
                    idempotency_key=args.request_id,
                )
            output.write(render_json(result.as_dict()) if output_format == "json" else render_default_account(result, args=args, managed=settings.managed_login_node))
            return 0
        if args.command == "status":
            from .overview_view import render_overview
            if args.cluster is not None:
                raise ConfigError("status is site-scoped and does not accept --cluster")
            account = args.account if args.account is not None else login_account
            if output_format == "tui":
                from concurrent.futures import ThreadPoolExecutor
                from .overview_view import overview_panel
                with ThreadPoolExecutor(max_workers=1) as worker:
                    loading = worker.submit(_load_ui_console)
                    result = client.account_overview(settings.site_id, account=account)
                    console = loading.result()
                console(file=output).print(overview_panel(result, work_dir=os.getcwd(), base_url=settings.base_url,
                                                        language=args.language))
                return 0
            result = client.account_overview(settings.site_id, account=account)
            if output_format == "json":
                output.write(render_json(result.as_dict()))
            else:
                output.write(render_overview(result, work_dir=os.getcwd(), language=args.language))
            return 0
        if args.command == "resources":
            from .render import render_resource_catalog
            if args.cluster is not None:
                raise ConfigError("resources catalog is site-scoped and does not accept --cluster")
            catalog = client.resource_catalog(settings.site_id)
            output.write(render_json(catalog.as_dict()) if output_format == "json" else render_resource_catalog(catalog))
            return 0
        if args.command == "storage":
            from .render import render_native_quota, render_storage_quota_summary
            from .storage_summary import render_storage_workspaces
            if args.cluster is not None:
                raise ConfigError("storage reads are site-scoped and do not accept --cluster")
            if args.storage_command == "directories":
                from .file_workspaces import authorized_org_shares, render_directories, render_shared_conda_example
                result = client.file_workspaces(site_id=settings.site_id, limit=args.limit, cursor=args.cursor)
                if args.example == "conda":
                    collected = list(result.values["items"])
                    seen = {row["workspace_ref"] for row in collected}
                    next_cursor = result.values["next_cursor"]
                    pages = 1
                    while args.cursor is None and not authorized_org_shares(collected) and next_cursor is not None and pages < 10:
                        page = client.file_workspaces(site_id=settings.site_id, limit=args.limit, cursor=next_cursor)
                        for row in page.values["items"]:
                            if row["workspace_ref"] not in seen:
                                seen.add(row["workspace_ref"])
                                collected.append(row)
                        next_cursor = page.values["next_cursor"]
                        pages += 1
                    output.write(render_shared_conda_example(
                        collected, site_id=settings.site_id, next_cursor=next_cursor,
                        args=args, limit=args.limit, explicit_page=args.cursor is not None))
                    return 0
                output.write(render_json(result.as_dict()) if output_format == "json" else
                    render_directories(result, args=args, limit=args.limit))
                return 0
            if args.storage_command == "workspaces":
                result = client.list_storage_workspaces(site_id=settings.site_id, limit=args.limit,
                                                       cursor=args.cursor, workspace_key=args.workspace_key)
                rendered = render_storage_workspaces
            elif args.storage_command == "native-quota":
                result = client.storage_native_quota(workspace_key=args.workspace_key, site_id=settings.site_id)
                rendered = render_native_quota
            else:
                result = client.storage_quota_summary(workspace_key=args.workspace_key, site_id=settings.site_id)
                rendered = render_storage_quota_summary
            output.write(render_json(result.as_dict()) if output_format == "json" else rendered(result, site_label=site_label()))
            return 0
        if args.command == "runs":
            from .managed_runs import render_managed_runs
            if args.cluster is not None:
                raise ConfigError("managed runs are site-scoped and do not accept --cluster")
            scope = {"workspace_key": getattr(args, "workspace_key", None), "site_id": settings.site_id}
            if args.runs_command == "workspaces":
                result = client.list_run_workspaces(site_id=settings.site_id, limit=args.limit,
                                                   cursor=args.cursor, workspace_key=args.workspace_key)
            elif args.runs_command == "recent":
                result = client.list_my_managed_runs(site_id=settings.site_id, limit=args.limit, cursor=args.cursor)
            elif args.runs_command == "list":
                result = client.list_managed_runs(**scope, limit=args.limit, cursor=args.cursor)
            elif args.runs_command == "show":
                result = client.managed_run(args.run_ref, **scope)
            elif args.runs_command == "cost":
                from .run_cost import render_run_cost
                result = client.managed_run_cost(args.run_ref, **scope)
            elif args.runs_command == "placement":
                from .run_placement import render_run_placement
                result = client.managed_run_placement(args.run_ref, **scope)
            elif args.runs_command == "stats":
                from .run_stats import render_run_stats
                result = client.managed_run_stats(args.run_ref, **scope)
            elif args.runs_command == "read":
                from .artifact_content import render_artifact_content
                result = client.managed_run_artifact_content(args.run_ref, **scope, artifact_ref=args.artifact_ref,
                    artifact_cursor=args.artifact_cursor, cursor=args.cursor)
            elif args.runs_command == "download":
                receipt = client.download_managed_run_artifact(args.run_ref, **scope, artifact_ref=args.artifact_ref,
                    artifact_cursor=args.artifact_cursor, output=args.output)
                from .managed_runs import terminal_log
                output.write(render_json(receipt) if output_format == "json" else
                    f"Saved {receipt['size_bytes']} bytes to {terminal_log(receipt['output'])}\n")
                return 0
            elif args.runs_command == "logs":
                result = client.managed_run_logs(args.run_ref, **scope, stream=args.stream,
                                                 cursor=args.cursor, max_bytes=args.max_bytes)
            else:
                result = client.managed_run_artifacts(args.run_ref, **scope, cursor=args.cursor, limit=args.limit)
            render = (render_artifact_content if args.runs_command == "read" else render_run_cost if args.runs_command == "cost" else
                      render_run_stats if args.runs_command == "stats" else
                      render_run_placement if args.runs_command == "placement" else render_managed_runs)
            output.write(render_json(result.as_dict()) if output_format == "json" else
                         render(result, **({} if args.runs_command == "read" else {"site_label": site_label()})))
            return 0
        if portal_job_read is not None:
            output.write(portal_job_read(args, client=client, settings=settings, site_label=site_label))
            return 0
        query = _job_query(args, settings=settings)

        if args.command == "jobs" and args.jobs_command == "list":
            result = client.list_jobs(query)
        elif args.command == "jobs" and args.jobs_command == "show":
            result = client.show_job(args.job_id, query)
        elif args.command == "jobs" and args.jobs_command == "allocation":
            result = client.job_allocation(args.job_id, query, interconnect=args.with_interconnect)
        elif args.command == "jobs" and args.jobs_command == "placement":
            result = client.job_placement(args.job_id, query)
        elif args.command == "jobs" and args.jobs_command == "cost":
            result = (client.job_cost(args.job_id, query) if args.job_id is not None
                      else client.running_estimates(query, job_id=args.billing_job_id, sort_by=args.sort))
        else:
            raise ContractError("the selected command is not implemented")

        from .render import (render_running_estimate_table, render_site_allocation,
                             render_site_jobs, render_site_placement, render_table)
        from .site_jobs import SiteJobAllocationResult, SiteJobResult
        from .site_placement import SiteJobPlacementResult

        if output_format == "json":
            output.write(render_json(result.as_dict()))
        elif args.jobs_command == "cost":
            width = shutil.get_terminal_size().columns if output.isatty() else 80
            output.write(render_running_estimate_table(result, width=width, site_label=site_label()))
        elif isinstance(result, SiteJobPlacementResult):
            output.write(render_site_placement(result, site_label=site_label()))
        elif isinstance(result, SiteJobAllocationResult):
            if args.with_interconnect:
                _load_ui_console()
                from .allocation_view import render_allocation
                output.write(render_allocation(result.as_dict(), width=shutil.get_terminal_size().columns if output.isatty() else 100,
                    color=output.isatty() and "NO_COLOR" not in env and env.get("TERM") != "dumb"))
            else:
                output.write(render_site_allocation(result, site_label=site_label()))
        elif isinstance(result, SiteJobResult):
            output.write(render_site_jobs(result, site_label=site_label(), detail=args.jobs_command == "show"))
        else:
            output.write(render_table(result, site_label=site_label(), detail=args.jobs_command == "show"))
        return 0
    except SaiCliError as exc:
        missing_session = isinstance(exc, AuthenticationError) and exc.code == "credentials_unavailable"
        missing_scope = isinstance(exc, ForbiddenError) and exc.code == "identity_scope_denied"
        preserve_reason = getattr(args, "_preserve_resource_error", False) and exc.http_status is not None
        if missing_session and settings is not None and not settings.use_cache and not env.get("SAI_TOKEN"):
            exc.code = "device_session_disabled"
            exc.message = "Device session storage is disabled; omit --no-cache to use device login."
            exc.recovery_command = exc.recovery_argv = ()
        elif ((missing_scope or missing_session)
                and args.command != "auth" and settings is not None and not env.get("SAI_TOKEN")):
            path = [args.command]
            subcommand = getattr(args, args.command + "_command", None)
            if args.command == "invitations" and subcommand == "accept" and not args.apply:
                subcommand = "show"
            if args.command == "projects" and subcommand == "enable-compute" and not args.apply:
                subcommand = "member"
            if args.command == "projects" and subcommand == "invite" and not args.apply:
                subcommand = "invitation"
            if subcommand:
                path.append(subcommand)
            from .discovery import authorization_path, describe, authorization_scopes
            operation = describe(parser, path)
            if operation["detailed"] and operation["operations"][0]["required_scopes"]:
                path = authorization_path(operation["operations"][0], args)
                required = authorization_scopes(parser, path)
                if missing_scope and not preserve_reason:
                    exc.message = "Permission is missing"
                if exc.code == "identity_scope_denied" or not set(required) <= set(settings.oidc_scope.split()):
                    exc.recovery_command = ("auth", "login", "--for", *path)
        from .render import prepare_error_recovery
        recovery_args = None if settings is not None and settings.managed_login_node else args
        prepare_error_recovery(exc, recovery_args, append_to_message=output_format != "json" or not preserve_reason)
        if (args.command == "status" and output_format in {"table", "tui"}
                and isinstance(exc, AuthenticationError) and exc.code == "credentials_unavailable"
                and exc.recovery_argv[:3] == ("sai", "auth", "login")):
            from .managed_runs import terminal_log
            import shlex
            login = terminal_log(shlex.join(exc.recovery_argv) if exc.recovery_argv else follow_up_command(recovery_args, "auth", "login"))
            errors.write(f"SAI account information: run {login} to sign in.\n" if args.language == "en-US"
                         else f"SAI 账户信息：运行 {login} 后可查看。\n")
        elif (args.command == "auth" and args.auth_command == "status"
                and output_format == "table" and isinstance(exc, AuthenticationError)
                and not env.get("SAI_TOKEN")
                and exc.code == "credentials_unavailable"
                and exc.recovery_argv[:3] == ("sai", "auth", "login")):
            from .contracts import ACCOUNT_VERIFICATION_PATH
            from .managed_runs import terminal_log
            import shlex
            login = terminal_log(shlex.join(exc.recovery_argv) if exc.recovery_argv else follow_up_command(recovery_args, "auth", "login"))
            errors.write(f"请运行 {login} 完成 CLI 登录。\n"
                         f"身份认证：{urljoin(transport.base_url, ACCOUNT_VERIFICATION_PATH)}\n")
        else:
            _emit_error(exc, output_format=output_format, stderr=errors)
        return exc.exit_code
    except KeyboardInterrupt:
        interrupted = SaiCliError(code="interrupted", message="operation interrupted", exit_code=130)
        _emit_error(interrupted, output_format=output_format, stderr=errors)
        return interrupted.exit_code
    except Exception:
        internal = ContractError("the client encountered an internal error", code="internal_error")
        _emit_error(internal, output_format=output_format, stderr=errors)
        return internal.exit_code


def entrypoint() -> None:
    raise SystemExit(main())
