from __future__ import annotations

import os
from pathlib import Path
import pwd
import subprocess

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "site/shell/default_workdir.bash"
USER = pwd.getpwuid(os.getuid()).pw_name


def _resolve(tmp_path: Path, rows: str, *, native_exit: int = 0, interactive_command: str | None = None):
    binaries = tmp_path / "bin"
    binaries.mkdir()
    for name, content in {
        "scontrol": "printf '%s\\n' 'ClusterName = cluster-a'\n",
        "sacctmgr": 'printf "%s\\n" "$TEST_ASSOC_ROWS"\nexit "$TEST_NATIVE_EXIT"\n',
    }.items():
        executable = binaries / name
        executable.write_text("#!/bin/bash\n" + content)
        executable.chmod(0o755)
    return subprocess.run(
        ["bash", "--noprofile", "--norc", "-ilc" if interactive_command else "-c",
         interactive_command or 'source "$1"; _sai_default_context', "bash", str(SCRIPT)],
        env={**os.environ, "HOME": str(tmp_path), "PATH": f"{binaries}:/usr/bin:/bin", "TEST_ASSOC_ROWS": rows,
             "TEST_NATIVE_EXIT": str(native_exit)},
        cwd=tmp_path,
        text=True, capture_output=True, timeout=10,
    )


@pytest.mark.parametrize("account,lineage,expected", [
    (f"private-{USER}", f"/private-{USER}", f"/home/{USER}"),  # public-scan: allow-test-vector
    ("org-example", "/org-example", f"/org/org-example/{USER}"),
    ("legacy-example", "/legacy-example", f"/org/legacy-example/{USER}"),
    ("proj-example", "/org-example/proj-example", "/org/org-example/proj-example"),
])
def test_default_identity_uses_own_site_association(tmp_path, account, lineage, expected):
    rows = f"cluster-a|{account}|{USER}||{lineage}/0-{USER}/"
    partition_row = f"cluster-a|{account}|{USER}|batch|{lineage}/0-{USER}/batch/"
    result = _resolve(tmp_path, rows + "\n" + partition_row)
    assert result.returncode == 0, result.stderr
    assert result.stdout == account + "\t" + expected + "\n"


@pytest.mark.parametrize("rows", [
    "",
    f"other-site|org-example|{USER}||/org-example/0-{USER}/",
    "cluster-a|org-example|someone-else||/org-example/0-someone-else/",
    f"cluster-a|private-someone-else|{USER}||/private-someone-else/0-{USER}/",
    f"cluster-a|proj-example|{USER}||/org-example/../proj-example/0-{USER}/",
    f"cluster-a|proj-example|{USER}||/org-example/proj-other/0-{USER}/",
    f"cluster-a|org-example|{USER}||/org-example/0-{USER}/|unexpected",
    f"cluster-a|org-example|{USER}|batch|/org-example/0-{USER}/other/",
    f"cluster-a|org-example|{USER}||/org-example/0-{USER}/\n"
    f"cluster-a|org-other|{USER}||/org-other/0-{USER}/",
])
def test_unresolved_identity_never_emits_a_guessed_path(tmp_path, rows):
    result = _resolve(tmp_path, rows)
    assert result.returncode != 0
    assert result.stdout == ""


def test_native_failure_does_not_print_a_path_or_native_diagnostic(tmp_path):
    result = _resolve(tmp_path, "provider output", native_exit=1)
    assert result.returncode != 0
    assert result.stdout == result.stderr == ""


def test_noninteractive_source_preserves_directory_and_does_not_query(tmp_path):
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-c", 'source "$1"; pwd', "bash", str(SCRIPT)],
        cwd=tmp_path, text=True, capture_output=True, check=True,
    )
    assert result.stdout.strip() == str(tmp_path)
    assert result.stderr == ""


def test_nested_login_shell_keeps_the_directory_selected_by_the_user(tmp_path):
    rows = f"cluster-a|private-{USER}|{USER}||/private-{USER}/0-{USER}/"
    result = _resolve(tmp_path, rows, interactive_command=(
        'source "$1"; cd "$HOME"; '
        'bash --noprofile --norc -ilc \'source "$1"; pwd\' bash "$1"'
    ))
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(tmp_path)


def test_applied_account_is_available_to_child_commands(tmp_path):
    rows = f"cluster-a|org-example|{USER}||/org-example/0-{USER}/"
    result = _resolve(tmp_path, rows, interactive_command=(
        'source "$1"; bash --noprofile --norc -c \'printf "%s\\n" "$_SAI_LOGIN_ACCOUNT"\''
    ))
    assert result.returncode == 0, result.stderr
    assert result.stdout == "org-example\n"


def test_prompt_dir_account_inference_agrees_with_job_submit_lua(tmp_path):
    from _lua_runtime import run_lua
    from test_job_submit_lua import _prelude, _snapshot
    import json

    snapshot = _snapshot(tmp_path / "lua")
    cases = [
        f"/home/{USER}",  # public-scan: allow-test-vector
        f"/home/{USER}/run/step 1",  # public-scan: allow-test-vector
        f"/home/{USER}/workdir_org-example/run",  # public-scan: allow-test-vector
        "/home/someone-else/run",  # public-scan: allow-test-vector
        f"/org/org-example/{USER}",
        "/org/org-example/share/conda",
        "/org/org-example/proj-study/exp",
        "/org/org-example/proj-study/../share",
        "/org/org-example/proj-UPPER/run",
        "/org/org-example/proj-study\n",
        "/org/org-example\n",
        f"/home/{USER}\n",  # public-scan: allow-test-vector
        f"/home/{USER}/run\n",  # public-scan: allow-test-vector
        "/org/org-example/proj-study/sub\n",
        "/var/scratch/unrecognized",
    ]
    for path in cases:
        proc = subprocess.run(
            [
                "bash",
                "--noprofile",
                "--norc",
                "-c",
                'shopt -s nocasematch; source "$1"; '
                'if _sai_infer_dir_account "$2" "$3"; then printf "%s" "$_SAI_INFERRED_ACCOUNT"; fi; '
                'shopt -q nocasematch',
                "bash",
                str(SCRIPT),
                path,
                USER,
            ],
            text=True,
            capture_output=True,
            check=True,
        )
        bash_inferred = proc.stdout or None
        expected_fallback = "fallback-acct"
        expected_lua = bash_inferred or expected_fallback
        run_lua(
            _prelude(snapshot)
            + f"""
local job = new_job({{
    user_name = {json.dumps(USER)},
    work_dir = {json.dumps(path)},
    account = nil,
    default_account = {json.dumps(expected_fallback)},
    tres_per_node = "gres/gpu:4",
}})
assert(slurm_job_submit(job, {{}}, 1000) == slurm.SUCCESS)
assert(job.account == {json.dumps(expected_lua)})
"""
        )


def test_interactive_prompt_tracks_cd_distinguishes_default_vs_unresolved_and_avoids_round_trips(tmp_path):
    sandbox = tmp_path / "root"
    personal = sandbox / "home" / USER / "work"
    org_dir = sandbox / "org" / "org-example" / USER
    project_dir = sandbox / "org" / "org-example" / "proj-study"
    unrecognized = sandbox / "scratch" / "adhoc"
    for directory in (personal, org_dir, project_dir, unrecognized):
        directory.mkdir(parents=True)

    # Create a sandboxed copy mapping canonical /home and /org roots into tmp_path
    # so an unprivileged interactive Bash session can actually `cd` across all four locations.
    sandbox_script = tmp_path / "default_workdir_sandbox.bash"
    text = SCRIPT.read_text(encoding="utf-8")
    text = text.replace(
        "    if _sai_infer_dir_account_inner \"$_sai_phys_pwd\" \"${_SAI_PROMPT_USER:-}\"; then",
        f"    _sai_phys_pwd=${{_sai_phys_pwd#{sandbox}}}\n"
        "    if _sai_infer_dir_account_inner \"$_sai_phys_pwd\" \"${_SAI_PROMPT_USER:-}\"; then",
    )
    sandbox_script.write_text(text, encoding="utf-8")

    calls_log = tmp_path / "slurm_calls.log"
    binaries = tmp_path / "bin"
    binaries.mkdir()
    for name, body in {
        "scontrol": f'printf "scontrol\\n" >> "{calls_log}"\nprintf "ClusterName = cluster-a\\n"\n',
        "sacctmgr": f'printf "sacctmgr\\n" >> "{calls_log}"\n'
                    f'printf "cluster-a|org-default|{USER}||/org-default/0-{USER}/\\n"\n',
    }.items():
        exe = binaries / name
        exe.write_text("#!/bin/bash\n" + body, encoding="utf-8")
        exe.chmod(0o755)

    session_commands = f"""
PS1='PROMPT> '
user_hook() {{ LAST_HOOK_RC=$?; HOOK_COUNT=$(( ${{HOOK_COUNT:-0}} + 1 )); return $LAST_HOOK_RC; }}
PROMPT_COMMAND='user_hook;'
source "{sandbox_script}"
source "{sandbox_script}"
cd "{personal}"
cd "{org_dir}"
false
cd "{project_dir}"
cd "{unrecognized}"
:
:
printf 'ENV_Check:%s|%s|%s|%s\\n' "${{_SAI_LOGIN_ACCOUNT:-}}" "${{SBATCH_ACCOUNT:-}}" "${{SLURM_ACCOUNT:-}}" "$HOOK_COUNT"
unset _SAI_LOGIN_ACCOUNT
cd "{unrecognized}"
exit 0
"""
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"_SAI_LOGIN_DIRECTORY_ENTERED", "_SAI_LOGIN_ACCOUNT", "SLURM_JOB_ID", "SLURM_JOBID", "PROMPT_COMMAND"}
    }
    env.update(HOME=str(personal.parent), PATH=f"{binaries}:/usr/bin:/bin")
    proc = subprocess.run(
        ["bash", "--noprofile", "--norc", "-il"],
        input=session_commands,
        env=env,
        cwd=str(unrecognized),
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert proc.returncode == 0
    assert "ENV_Check:org-default|||11" in proc.stdout or "ENV_Check:org-default|||" in proc.stdout
    # Bash prints expanded PS1 to stderr in interactive mode.
    prompts = [line for line in proc.stderr.splitlines() if "PROMPT>" in line]
    rendered = "\n".join(prompts)
    assert f"[acct:private-{USER}] PROMPT>" in rendered
    assert "[acct:org-example] PROMPT>" in rendered
    assert "[acct:proj-study] PROMPT>" in rendered
    assert "[acct:org-default (default)] PROMPT>" in rendered
    assert "[acct:unresolved] PROMPT>" in rendered
    # Duplicate sourcing must never duplicate the badge.
    assert "[acct:" not in rendered.replace(f"[acct:private-{USER}] ", "").replace(
        "[acct:org-example] ", ""
    ).replace("[acct:proj-study] ", "").replace("[acct:org-default (default)] ", "").replace(
        "[acct:unresolved] ", ""
    )
    # Only the initial login lookup touched scontrol/sacctmgr; cd and prompt repaints made zero scheduler calls.
    assert calls_log.read_text(encoding="utf-8").splitlines() == ["scontrol", "sacctmgr"]


def test_array_prompt_command_and_noninteractive_shells_are_preserved(tmp_path):
    # Array PROMPT_COMMAND preservation + exit-code ($?) preservation across prompt hooks.
    proc = subprocess.run(
        [
            "bash",
            "--noprofile",
            "--norc",
            "-i",
        ],
        input=(
            "PS1='P$?$'\\n\n"
            "hook_a() { local rc=$?; HOOK_A_SEEN=$rc; return $rc; }\n"
            "hook_b() { PS1='Custom> '; }\n"
            "declare -ax PROMPT_COMMAND=(hook_a hook_b)\n"
            f'source "{SCRIPT}"\n'
            f'source "{SCRIPT}"\n'
            "(exit 7)\n"
            'printf "SEEN=%s|BADGE=%s\\n" "$HOOK_A_SEEN" "$_SAI_PROMPT_BADGE"\n'
            "exit 0\n"
        ),
        env={**os.environ, "_SAI_LOGIN_ACCOUNT": "org-example", "_SAI_LOGIN_DIRECTORY_ENTERED": "1"},
        cwd=str(tmp_path),
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert proc.returncode == 0
    assert "SEEN=7|BADGE=[acct:org-example (default)] " in proc.stdout
    assert "[acct:org-example (default)] Custom> " in proc.stderr

    # Non-interactive shell keeps PS1, PROMPT_COMMAND and stdout untouched.
    non_interactive = subprocess.run(
        [
            "bash",
            "--noprofile",
            "--norc",
            "-c",
            'PROMPT_COMMAND=custom_hook; source "$1"; printf "%s|%s\\n" "${PROMPT_COMMAND:-}" "${_SAI_PROMPT_BADGE:-}"',
            "bash",
            str(SCRIPT),
        ],
        cwd=str(tmp_path),
        text=True,
        capture_output=True,
        check=True,
    )
    assert non_interactive.stdout == "custom_hook|\n"
    assert non_interactive.stderr == ""


def test_nocasematch_nopromptvars_and_trailing_newline_directory_in_interactive_shell(tmp_path):
    sandbox = tmp_path / "root"
    upper_proj = sandbox / "org" / "lab" / "proj-UPPER" / "run"
    newline_proj = sandbox / "org" / "lab" / "proj-study\n"
    valid_proj = sandbox / "org" / "lab" / "proj-study"
    for directory in (upper_proj, newline_proj, valid_proj):
        directory.mkdir(parents=True)

    sandbox_script = tmp_path / "default_workdir_shopt.bash"
    text = SCRIPT.read_text(encoding="utf-8").replace(
        '    if _sai_infer_dir_account_inner "$_sai_phys_pwd" "${_SAI_PROMPT_USER:-}"; then',
        f'    _sai_phys_pwd=${{_sai_phys_pwd#{sandbox}}}\n'
        '    if _sai_infer_dir_account_inner "$_sai_phys_pwd" "${_SAI_PROMPT_USER:-}"; then',
    )
    sandbox_script.write_text(text, encoding="utf-8")

    commands = (
        "PS1='PROMPT> '\n"
        "shopt -s nocasematch\n"
        "shopt -u promptvars\n"
        "prev_hook() { PREV_RC=$?; return $PREV_RC; }\n"
        "PROMPT_COMMAND=prev_hook\n"
        f'source "{sandbox_script}"\n'
        f'cd "{upper_proj}"\n'
        "true\n"
        'printf "STATE1:rc=%s|prev=%s|acct=%s|nocase=%s|pvars=%s\\n" '
        '"$?" "$PREV_RC" "$_SAI_PROMPT_ACCOUNT" '
        '"$(shopt -q nocasematch && echo on || echo off)" '
        '"$(shopt -q promptvars && echo on || echo off)"\n'
        f'cd "{valid_proj}"\n'
        'printf "STATE2:acct=%s\\n" "$_SAI_PROMPT_ACCOUNT"\n'
        f'cd "{sandbox / "org" / "lab"}"$'"'/proj-study\\n'"'\n'
        'printf "STATE3:acct=%s|nocase=%s|pvars=%s\\n" '
        '"$_SAI_PROMPT_ACCOUNT" '
        '"$(shopt -q nocasematch && echo on || echo off)" '
        '"$(shopt -q promptvars && echo on || echo off)"\n'
        "exit 0\n"
    )
    proc = subprocess.run(
        ["bash", "--noprofile", "--norc", "-i"],
        input=commands,
        env={
            **os.environ,
            "_SAI_LOGIN_ACCOUNT": "org-default",
            "_SAI_LOGIN_DIRECTORY_ENTERED": "1",
        },
        cwd=str(tmp_path),
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert proc.returncode == 0, proc.stderr
    assert "STATE1:rc=0|prev=0|acct=lab|nocase=on|pvars=off" in proc.stdout
    assert "STATE2:acct=proj-study" in proc.stdout
    assert "STATE3:acct=lab|nocase=on|pvars=off" in proc.stdout
    # Under shopt -u promptvars, PS1 must show concrete [acct:...] badges, never literal ${_SAI_PROMPT_BADGE}.
    assert "_SAI_PROMPT_BADGE" not in proc.stderr
    assert "[acct:proj-UPPER]" not in proc.stderr
    assert "[acct:lab] PROMPT>" in proc.stderr
    assert "[acct:proj-study] PROMPT>" in proc.stderr
