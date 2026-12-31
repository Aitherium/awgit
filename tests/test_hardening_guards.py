"""Regression tests for awgit CLI importability, MCP robustness, lease/worktree guards,
and hooks."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from awgit import cache_maintenance, cli, leases, mcp_server, worktree


def test_cli_imports_and_gh_proc_helper_works():
    assert callable(cli._gh_proc)
    assert callable(cli.main)


def test_mcp_handle_rejects_non_dict_params_and_arguments():
    r1 = mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": "bad"})
    assert r1 is not None and r1["error"]["code"] == -32602

    r2 = mcp_server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": ["bad"]})
    assert r2 is not None and r2["error"]["code"] == -32602

    r3 = mcp_server.handle({
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {"name": "status", "arguments": "not-an-object"},
    })
    assert r3 is not None and r3["result"]["isError"] is True
    assert "must be an object" in r3["result"]["structuredContent"]["error"]


def test_lease_reload_handles_non_dict_json_and_heartbeat_refuses_expired(tmp_path):
    store = tmp_path / "leases.json"
    store.write_text("[]", encoding="utf-8")
    reg = leases.LeaseRegistry(data_root=tmp_path)
    assert reg.active_leases() == []

    granted = reg.acquire("alice", ["foo.py"], ttl_sec=0)
    assert len(granted) == 1
    assert reg.heartbeat("alice", [granted[0].lease_id]) == 0
    assert reg.active_leases() == []


def test_worktree_create_refuses_traversal_and_flag_names(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@e.com", "-c", "user.name=T", "commit", "-q", "-m", "init"],
        cwd=repo,
        check=True,
    )
    for bad_name in ("", "../escape", "/tmp/abs", "-flag"):
        ok, msg, target = worktree.create(bad_name, cwd=repo)
        assert ok is False and target is None, (bad_name, msg)
    ok, _msg, target = worktree.create("ok-name", cwd=repo, branch="--evil")
    assert ok is False and target is None


def test_cache_maintenance_recognizes_git_maintenance_as_writer(tmp_path):
    proc_dir = tmp_path / "proc"
    fake_pid = proc_dir / "999999"
    fake_pid.mkdir(parents=True)
    (fake_pid / "cmdline").write_bytes(b"/usr/bin/git\x00maintenance\x00run\x00--auto\x00")
    found = cache_maintenance.writers_running(proc=str(proc_dir))
    assert any("999999" in line and "maintenance" in line for line in found)


def test_vcs_lease_check_hook_fails_closed_when_env_enforced_and_awgit_missing(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    hook = (
        Path(__file__).resolve().parents[1] / "awgit" / "hooks" / "pre-commit.d" / "vcs-lease-check"
    )
    # Empty PATH with only basic POSIX bin holding git (no awgit / python) -> must fail closed
    # under VCS_LEASES_ENFORCE=1
    shim_bin = tmp_path / "bin"
    shim_bin.mkdir()
    git_real = subprocess.run(
        ["which", "git"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    ).stdout.strip()
    os.symlink(git_real, shim_bin / "git")

    env = {"PATH": str(shim_bin), "VCS_LEASES_ENFORCE": "1"}
    proc = subprocess.run(
        ["/bin/sh", str(hook)],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc.returncode == 1
    assert "CANNOT RUN" in proc.stderr

    env_optout = {"PATH": str(shim_bin)}
    proc2 = subprocess.run(
        ["/bin/sh", str(hook)],
        cwd=repo,
        env=env_optout,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc2.returncode == 0
