"""Native account choices and local submission account preview."""
from __future__ import annotations

from argparse import Namespace
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
import os
import re
import shutil
import time
from typing import Any

from .errors import ConfigError, ContractError, UnavailableError
from .local_quota import _path_text
from .native_account_tree import associations
from .native_process import read_native_json, read_native_output
from .native_values import (
    invalid_native,
    local_options,
    native_environment,
    native_header,
    native_text,
    native_user,
)

_PATH_TOKEN = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_SETTLED_DEFAULT_LOOKUP_SECONDS = 0.75


def _work_dir_components(path: str) -> list[str] | None:
    try:
        encoded = os.fsencode(path)
    except UnicodeError:
        return None
    if not path or len(encoded) > 4096 or not path.startswith("/"):
        return None
    components: list[str] = []
    for part in path.split("/"):
        if not part or part == ".":
            continue
        if part == "..":
            if components:
                components.pop()
        else:
            components.append(part)
    return components


def inferred_directory_account(work_dir: str, username: str) -> str | None:
    """Apply the controller's lexical path-to-account rule without storage I/O."""
    components = _work_dir_components(work_dir)
    if components is None or len(components) < 2 or not username:
        return None
    root, owner = components[0], components[1]
    child = components[2] if len(components) >= 3 else None
    if _PATH_TOKEN.fullmatch(root) is None or _PATH_TOKEN.fullmatch(owner) is None:
        return None
    if root == "org":
        if child is not None and _PATH_TOKEN.fullmatch(child) is not None and child.startswith("proj-"):
            return child
        return owner
    if root != "home" or owner != username:
        return None
    if child and child.startswith("workdir_"):
        return None
    return f"private-{username}"


def select_submission_account(
    *,
    explicit_account: str | None,
    directory_account: str | None,
    default_account: str | None,
    default_account_state: str,
) -> tuple[str | None, str]:
    """Resolve submission account precedence: explicit > directory > scheduler default."""
    if explicit_account:
        return explicit_account, "explicit"
    if directory_account:
        return directory_account, "directory"
    if default_account:
        return default_account, "default"
    if default_account_state == "unknown":
        return None, "unknown"
    return None, "none"


def _clean_explicit_account(value: str | None, *, label: str = "--account") -> str | None:
    if value is None:
        return None
    message = f"{label} must be a single valid Slurm account name"
    try:
        clean = native_text(value, required=True)
    except ContractError:
        raise ConfigError(message) from None
    if clean != value or len(value) > 64 or any(char.isspace() or char in ",/|" for char in value):
        raise ConfigError(message)
    return value


def _resolve_explicit_account(
    cli_account: str | None, environ: Mapping[str, str]
) -> tuple[str | None, str | None]:
    """Follow sbatch precedence: command-line -A/--account > non-empty SBATCH_ACCOUNT."""
    if cli_account is not None:
        return _clean_explicit_account(cli_account, label="--account"), "cli"
    env_account = environ.get("SBATCH_ACCOUNT")
    if env_account:
        return _clean_explicit_account(env_account, label="SBATCH_ACCOUNT"), "SBATCH_ACCOUNT"
    return None, None


def _effective_work_dir(chdir: str | None) -> str:
    cwd = os.getcwd()
    if chdir is None:
        return cwd
    if not isinstance(chdir, str) or not chdir or "\x00" in chdir:
        raise ConfigError("--chdir requires a nonempty directory path without NUL")
    if chdir.startswith("/"):
        return chdir
    return (cwd.rstrip("/") or "") + "/" + chdir


def _read_default_account(
    *, user: str, environ: Mapping[str, str], timeout: float
) -> tuple[str | None, str | None, str]:
    clean_env = {
        key: value
        for key, value in native_environment(environ, filter_prefix="SQUEUE_").items()
        if not key.startswith(("SACCTMGR_", "SCONTROL_", "SBATCH_", "SALLOC_", "SRUN_", "SLURM_ACCOUNT"))
    }
    search_path = clean_env.get("PATH", "")
    if not shutil.which("scontrol", path=search_path) or not shutil.which("sacctmgr", path=search_path):
        return None, None, "unknown"

    deadline = time.monotonic() + timeout
    cluster: str | None = None
    try:
        context = read_native_json(["scontrol", "--json", "ping"], environ=clean_env, timeout=timeout)
        cluster, _ = native_header(context)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return cluster, None, "unknown"
        raw = read_native_output(
            [
                "sacctmgr",
                "-nP",
                "show",
                "assoc",
                "OnlyDefaults",
                "where",
                f"cluster={cluster}",
                f"user={user}",
                "format=Cluster,Account,User,Partition,Lineage",
            ],
            environ=clean_env,
            timeout=remaining,
            max_output_bytes=65536,
            reject_stderr=True,
        )
        text = raw.decode("utf-8")
    except (UnavailableError, ContractError, UnicodeError):
        return cluster, None, "unknown"

    rows = [line for line in text.splitlines() if line]
    if not rows:
        return cluster, None, "none"

    defaults: set[str] = set()
    for row in rows:
        fields = row.split("|")
        if len(fields) != 5:
            return cluster, None, "unknown"
        row_cluster, account, row_user, partition, lineage = fields
        try:
            checked_row = native_text(row)
        except ContractError:
            return cluster, None, "unknown"
        if (
            checked_row != row
            or row_cluster != cluster
            or row_user != user
            or not account
            or len(account) > 64
            or any(char in account for char in ",/|")
            or not lineage.startswith("/")
            or not lineage.endswith("/")
        ):
            return cluster, None, "unknown"
        path = ["root", *lineage.split("/")[1:-1]]
        tail = ["0-" + user, partition] if partition else ["0-" + user]
        if path[-len(tail) :] != tail:
            return cluster, None, "unknown"
        del path[-len(tail) :]
        if not path or path[-1] != account or not all(path):
            return cluster, None, "unknown"
        defaults.add(account)

    if len(defaults) != 1:
        return cluster, None, "unknown"
    return cluster, next(iter(defaults)), "resolved"


@dataclass(frozen=True)
class LocalAccounts:
    values: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return self.values


@dataclass(frozen=True)
class SubmissionAccountPreview:
    values: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return dict(self.values)


def read_local_accounts(args: Namespace, *, environ: Mapping[str, str]) -> LocalAccounts:
    timeout = local_options(args, command="account local")
    user = native_user()
    if not user or native_text(user) != user or any(char in user for char in ",/|"):
        raise invalid_native()
    cluster, rows = associations(user=user, environ=environ, timeout=timeout)
    return LocalAccounts({"schema_version": "native.accounts/v1", "source": "sacctmgr",
        "authority": "native", "cluster": cluster, "actor": {"user": user, "uid": os.geteuid()},
        "observed_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "accounts": sorted({account for account, _, _ in rows})})


def read_submission_account_preview(
    args: Namespace, *, environ: Mapping[str, str]
) -> SubmissionAccountPreview:
    timeout = local_options(args, command="account preview")
    user = native_user()
    if not user or native_text(user) != user or any(char in user for char in ",/|"):
        raise invalid_native()
    explicit, explicit_source = _resolve_explicit_account(getattr(args, "account", None), environ)
    work_dir = _effective_work_dir(getattr(args, "chdir", None))
    directory_account = inferred_directory_account(work_dir, user)
    lookup_timeout = (
        min(timeout, _SETTLED_DEFAULT_LOOKUP_SECONDS)
        if (explicit is not None or directory_account is not None)
        else timeout
    )
    cluster, default_account, default_state = _read_default_account(
        user=user, environ=environ, timeout=lookup_timeout
    )
    selected, source = select_submission_account(
        explicit_account=explicit,
        directory_account=directory_account,
        default_account=default_account,
        default_account_state=default_state,
    )
    return SubmissionAccountPreview(
        {
            "schema_version": "native.account-preview/v1",
            "source": "submission_policy",
            "authority": "preview",
            "recorded_by_slurm": False,
            "cluster": cluster,
            "actor": {"user": user, "uid": os.geteuid()},
            "observed_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
            "work_dir": work_dir,
            "explicit_account": explicit,
            "explicit_source": explicit_source,
            "directory_account": directory_account,
            "default_account": default_account,
            "default_account_state": default_state,
            "selected_account": selected,
            "selection_source": source,
        }
    )


def render_submission_account_preview(result: SubmissionAccountPreview) -> str:
    value = result.values
    work_dir = _path_text(value["work_dir"])
    selected = value["selected_account"]
    source = value["selection_source"]
    explicit_origin = (
        "SBATCH_ACCOUNT" if value.get("explicit_source") == "SBATCH_ACCOUNT" else "-A/--account"
    )
    directory_account = value["directory_account"]
    default_account = value["default_account"]
    default_state = value["default_account_state"]

    if source == "explicit":
        if directory_account is None:
            source_detail = f"explicit ({explicit_origin}; directory unresolved)"
        elif directory_account == selected:
            source_detail = f"explicit ({explicit_origin}; matches directory {directory_account})"
        else:
            source_detail = f"explicit ({explicit_origin}; overrides directory {directory_account})"
    elif source == "directory":
        if default_account and default_account != selected:
            source_detail = f"directory ({work_dir}; Slurm default is {default_account})"
        else:
            source_detail = f"directory ({work_dir})"
    elif source == "default":
        source_detail = f"Slurm default (directory {work_dir} unresolved)"
    elif source == "unknown":
        source_detail = f"unknown (directory {work_dir} unresolved; Slurm default lookup unavailable)"
    else:
        source_detail = f"none (directory {work_dir} unresolved; no Slurm default account)"

    default_display = (
        default_account
        if default_account is not None
        else ("unknown" if default_state == "unknown" else "none")
    )
    lines = [
        f"Expected account (preview): {selected if selected is not None else source}",
        f"Selection source: {source_detail}",
        f"Directory account: {directory_account or 'unresolved'} ({work_dir})",
        f"Slurm default account: {default_display}",
    ]
    if value["explicit_account"] is not None:
        lines.insert(2, f"Explicit account: {value['explicit_account']} ({explicit_origin})")
    lines.append(
        "Preview only (script #SBATCH directives are not inspected); "
        "Slurm authorizes and records the job account at submission."
    )
    return "\n".join(lines) + "\n"
