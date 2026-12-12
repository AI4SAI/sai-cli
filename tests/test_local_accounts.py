"""Native choice discovery is scoped to the actual Unix user, never a Portal login."""
import json
import os
from pathlib import Path
import pwd

import pytest

from test_local_jobs import invoke, native_client, native_job
from test_native_account_tree import tree_client


@pytest.mark.parametrize('prefix', [False, True])
def test_current_uid_accounts_use_shared_bounded_associations_without_portal(tree_client, monkeypatch, prefix):
    env, _, _ = tree_client
    user = pwd.getpwuid(os.geteuid()).pw_name
    env['TREE_ROWS'] = (f'cluster-a|research|{user}||/research/0-{user}/\n'
                        f'cluster-a|research|{user}|batch|/research/0-{user}/batch/\n'
                        f'cluster-a|project-a|{user}|batch|/research/project-a/0-{user}/batch/\n')
    monkeypatch.setattr('sai_cli.config.resolve_settings', lambda *a: pytest.fail('Portal initialized'))
    words = ['--timeout', '2', 'account', 'local'] if prefix else ['account', 'local', '--timeout', '2']
    code, raw, error = invoke(env, *words)
    assert code == 0 and not error, error
    value = json.loads(raw)
    assert value['accounts'] == ['project-a', 'research']
    assert value['actor'] == {'user': user, 'uid': os.geteuid()}
    assert value['authority'] == 'native' and value['cluster'] == 'cluster-a'
    calls = [json.loads(line) for line in Path(env['TREE_CALLS']).read_text().splitlines()]
    assert len(calls) == 2 and not any(call['unexpected_env'] for call in calls)
    assert calls[1]['argv'] == ['-nP','show','assoc','where','cluster=cluster-a',f'user={user}',
                               'format=Cluster,Account,User,Partition,Lineage']
    assert not Path(env['NATIVE_CALL']).exists()


@pytest.mark.parametrize('kind', ['user', 'cluster', 'inconsistent', 'escape', 'failure', 'oversize'])
def test_invalid_or_out_of_scope_discovery_is_not_a_partial_choice_list(tree_client, kind):
    env, _, _ = tree_client
    user = pwd.getpwuid(os.geteuid()).pw_name
    row = f'cluster-a|research|{user}||/research/0-{user}/\n'
    env['TREE_ROWS'] = row
    if kind == 'user':
        env['TREE_ROWS'] += 'cluster-a|private-example|another||/private-example/0-another/\n'
    elif kind == 'cluster':
        env['TREE_ROWS'] += row.replace('cluster-a', 'cluster-b')
    elif kind == 'inconsistent':
        env['TREE_ROWS'] += row.replace('/research/', '/another/research/')
    elif kind == 'escape':
        env['TREE_ROWS'] += row.replace('research|', 'unsafe\x1b[31m|')
    else:
        env['TREE_SCENARIO'] = kind
    code, raw, error = invoke(env, 'account', 'local')
    assert code in (6, 7) and not raw
    assert 'private-example' not in error and 'provider-private-detail' not in error


def test_empty_associations_are_valid_and_connection_overrides_are_rejected(tree_client):
    env, _, _ = tree_client
    env['TREE_ROWS'] = ''
    code, raw, error = invoke(env, 'account', 'local')
    assert code == 0 and json.loads(raw)['accounts'] == [] and not error
    before = Path(env['TREE_CALLS']).read_bytes()
    assert invoke(env, 'account', 'local', '--site', 'another')[0] == 2
    assert Path(env['TREE_CALLS']).read_bytes() == before


def test_submission_preview_matches_lua_policy_across_directories_and_explicit_overrides(
    tree_client, tmp_path, monkeypatch
):
    from _lua_runtime import run_lua
    from test_job_submit_lua import _prelude, _snapshot

    env, _, _ = tree_client
    user = pwd.getpwuid(os.geteuid()).pw_name
    default_acct = "org-default"
    env["TREE_ROWS"] = (
        f"cluster-a|{default_acct}|{user}||/{default_acct}/0-{user}/\n"
        f"cluster-a|{default_acct}|{user}|batch|/{default_acct}/0-{user}/batch/\n"
    )
    monkeypatch.setattr("sai_cli.config.resolve_settings", lambda *a: pytest.fail("Portal initialized"))
    snapshot = _snapshot(tmp_path / "lua")

    cases = [
        (f"/home/{user}/exp", None, f"private-{user}", "directory"),  # public-scan: allow-test-vector
        (f"/org/org-example/{user}/exp", None, "org-example", "directory"),
        ("/org/org-example/proj-study/run", None, "proj-study", "directory"),
        ("/org/org-example/proj-study\n", None, "org-example", "directory"),
        ("/org/org-example\n", None, default_acct, "default"),
        (f"/home/{user}\n", None, default_acct, "default"),  # public-scan: allow-test-vector
        ("/var/scratch/unrecognized", None, default_acct, "default"),
        (f"/home/{user}/workdir_org-example/run", None, default_acct, "default"),  # public-scan: allow-test-vector
        ("/org/org-example/proj-study/run", "proj-study", "proj-study", "explicit"),
        ("/org/org-example/proj-study/run", f"private-{user}", f"private-{user}", "explicit"),
        ("/var/scratch/unrecognized", "proj-study", "proj-study", "explicit"),
    ]
    for work_dir, explicit, expected_account, expected_source in cases:
        argv = ["account", "preview", "-D", work_dir]
        if explicit is not None:
            argv += ["-A", explicit]
        code, raw, err = invoke(env, *argv)
        assert code == 0 and not err, err
        preview = json.loads(raw)
        assert preview["schema_version"] == "native.account-preview/v1"
        assert preview["authority"] == "preview" and preview["recorded_by_slurm"] is False
        assert preview["selected_account"] == expected_account
        assert preview["selection_source"] == expected_source
        assert preview["default_account"] == default_acct
        assert preview["default_account_state"] == "resolved"

        code, table, err = invoke(env, *argv, "--format", "table")
        assert code == 0 and not err
        assert f"Expected account (preview): {expected_account}" in table
        assert (expected_source if expected_source != "default" else "Slurm default") in table
        assert (
            "Preview only (script #SBATCH directives are not inspected); "
            "Slurm authorizes and records the job account at submission."
        ) in table

        # Verify exact agreement with the controller job_submit.lua record & user_msg on stderr.
        prefix = json.dumps("计费账户：" + expected_account + "（", ensure_ascii=False)
        run_lua(
            _prelude(snapshot)
            + f"""
local job = new_job({{
    user_name = {json.dumps(user)},
    work_dir = {json.dumps(work_dir, ensure_ascii=False)},
    account = {json.dumps(explicit) if explicit is not None else "nil"},
    default_account = {json.dumps(default_acct)},
    tres_per_node = "gres/gpu:4",
}})
assert(slurm_job_submit(job, {{}}, 1000) == slurm.SUCCESS)
assert(job.account == {json.dumps(expected_account)})
assert(#messages == 1 and string.find(messages[1], {prefix}, 1, true) == 1)
assert(not string.find(messages[1], string.char(10), 1, true))
"""
        )


def test_submission_preview_keeps_unavailable_default_lookup_unknown_and_supports_relative_chdir(
    tree_client, tmp_path, monkeypatch
):
    env, _, _ = tree_client
    user = pwd.getpwuid(os.geteuid()).pw_name
    env["TREE_SCENARIO"] = "failure"
    monkeypatch.chdir(tmp_path)

    # Unrecognized directory + unavailable lookup -> unknown (not guessed or personal).
    code, raw, err = invoke(env, "account", "preview", "--chdir", "relative/sub")
    assert code == 0 and not err
    unknown = json.loads(raw)
    assert unknown["work_dir"] == f"{tmp_path}/relative/sub"
    assert unknown["default_account"] is None and unknown["default_account_state"] == "unknown"
    assert unknown["selected_account"] is None and unknown["selection_source"] == "unknown"
    assert unknown["recorded_by_slurm"] is False

    code, table, err = invoke(env, "--timeout", "2", "account", "preview", "-D", "relative/sub", "--format", "table")
    assert code == 0 and not err
    assert "Expected account (preview): unknown" in table
    assert "Slurm default account: unknown" in table

    # Directory-inferred selection still works while default lookup remains unknown.
    code, raw, err = invoke(env, "account", "preview", "-D", "/org/org-example/proj-alpha")
    assert code == 0 and not err
    by_dir = json.loads(raw)
    assert by_dir["selected_account"] == "proj-alpha" and by_dir["selection_source"] == "directory"
    assert by_dir["default_account"] is None and by_dir["default_account_state"] == "unknown"

    # Empty OnlyDefaults (Slurm responded: no default) is distinct from unavailable lookup.
    del env["TREE_SCENARIO"]
    env["TREE_ROWS"] = ""
    code, raw, err = invoke(env, "account", "preview", "-D", "/var/scratch/no-default")
    assert code == 0 and not err
    no_default = json.loads(raw)
    assert no_default["default_account"] is None and no_default["default_account_state"] == "none"
    assert no_default["selected_account"] is None and no_default["selection_source"] == "none"

    # Implicit cwd (without -D) and parsable submission output compatibility.
    personal_dir = tmp_path / "org" / "org-example" / "proj-study"
    personal_dir.mkdir(parents=True)
    monkeypatch.chdir(personal_dir)
    # Using a synthetic non-canonical tmp_path root keeps directory unresolved, falling back cleanly.
    code, raw, err = invoke(env, "account", "preview")
    assert code == 0 and not err and json.loads(raw)["work_dir"] == str(personal_dir)

    # Reject remote selectors and malformed explicit accounts.
    assert invoke(env, "account", "preview", "--site", "site-a")[0] == 2
    assert invoke(env, "account", "preview", "-A", "bad,account")[0] == 2
    assert invoke(env, "account", "preview", "-A", "bad\x1baccount")[0] == 2


def test_preview_rejects_non_utf8_account_only_if_selected():
    broken = os.fsdecode(b"proj-\xff")
    env = {"PATH": "", "SBATCH_ACCOUNT": broken}
    for options, label in [((), "SBATCH_ACCOUNT"), (("-A", broken), "--account")]:
        code, out, error = invoke(env, "account", "preview", *options)
        assert code == 2 and not out
        assert label in json.loads(error)["error"]["message"]
    code, out, error = invoke(env, "account", "preview", "-A", "proj-ok")
    assert code == 0 and not error and json.loads(out)["selected_account"] == "proj-ok"


def test_submission_preview_honors_sbatch_account_precedence_and_does_not_block_settled_choices(
    tree_client, tmp_path
):
    import sys
    import time

    env, _, _ = tree_client
    user = pwd.getpwuid(os.geteuid()).pw_name
    env["TREE_ROWS"] = f"cluster-a|org-default|{user}||/org-default/0-{user}/\n"

    # 1. SBATCH_ACCOUNT overrides directory inference and native default (was previously misreported as directory).
    with_env = {**env, "SBATCH_ACCOUNT": "org-env"}
    code, raw, err = invoke(with_env, "account", "preview", "-D", "/org/org-example/proj-study")
    assert code == 0 and not err
    parsed = json.loads(raw)
    assert parsed["selected_account"] == "org-env"
    assert parsed["selection_source"] == "explicit"
    assert parsed["explicit_account"] == "org-env"
    assert parsed["explicit_source"] == "SBATCH_ACCOUNT"
    assert parsed["directory_account"] == "proj-study"
    assert parsed["default_account"] == "org-default"

    code, table, err = invoke(with_env, "account", "preview", "-D", "/org/org-example/proj-study", "--format", "table")
    assert code == 0 and not err
    assert "Expected account (preview): org-env" in table
    assert "Selection source: explicit (SBATCH_ACCOUNT; overrides directory proj-study)" in table
    assert "Explicit account: org-env (SBATCH_ACCOUNT)" in table
    assert "script #SBATCH directives are not inspected" in table

    # 2. Command-line -A overrides SBATCH_ACCOUNT (including malformed SBATCH_ACCOUNT).
    code, raw, err = invoke(
        {**env, "SBATCH_ACCOUNT": "bad,env"},
        "account",
        "preview",
        "-D",
        "/org/org-example/proj-study",
        "-A",
        "proj-cli",
    )
    assert code == 0 and not err
    cli_parsed = json.loads(raw)
    assert cli_parsed["selected_account"] == "proj-cli"
    assert cli_parsed["explicit_source"] == "cli"

    # 3. Empty SBATCH_ACCOUNT falls through to directory; malformed SBATCH_ACCOUNT without -A fails closed.
    code, raw, err = invoke({**env, "SBATCH_ACCOUNT": ""}, "account", "preview", "-D", "/org/org-example/proj-study")
    assert code == 0 and json.loads(raw)["selected_account"] == "proj-study"
    assert invoke({**env, "SBATCH_ACCOUNT": "bad,env"}, "account", "preview", "-D", "/org/org-example/proj-study")[0] == 2

    # 4. Already-settled explicit or directory choice does not block for the 10s default timeout when sacctmgr stalls.
    slow_bin = tmp_path / "slow-bin"
    slow_bin.mkdir()
    (slow_bin / "scontrol").write_text(
        f"#!{sys.executable}\nimport json\nprint(json.dumps({{'errors':[],'warnings':[],'meta':{{'slurm':{{'cluster':'cluster-a'}}}}}}))\n",
        encoding="utf-8",
    )
    (slow_bin / "sacctmgr").write_text(f"#!{sys.executable}\nimport time\ntime.sleep(5)\n", encoding="utf-8")
    (slow_bin / "scontrol").chmod(0o755)
    (slow_bin / "sacctmgr").chmod(0o755)
    slow_env = {"PATH": str(slow_bin)}

    t0 = time.monotonic()
    code, raw, err = invoke(slow_env, "account", "preview", "-D", "/org/org-example/proj-study")
    elapsed_dir = time.monotonic() - t0
    assert code == 0 and not err and elapsed_dir < 1.8
    settled_dir = json.loads(raw)
    assert settled_dir["selected_account"] == "proj-study" and settled_dir["selection_source"] == "directory"
    assert settled_dir["default_account"] is None and settled_dir["default_account_state"] == "unknown"

    t1 = time.monotonic()
    code, table, err = invoke(
        {**slow_env, "SBATCH_ACCOUNT": "org-env"},
        "account",
        "preview",
        "-D",
        "/org/org-example/proj-study",
        "--format",
        "table",
    )
    elapsed_exp = time.monotonic() - t1
    assert code == 0 and not err and elapsed_exp < 1.8
    assert "Selection source: explicit (SBATCH_ACCOUNT; overrides directory proj-study)" in table
