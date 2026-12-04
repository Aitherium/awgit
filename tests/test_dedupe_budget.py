"""dedupe_report: size prefilter, budget, resume and sha cache (issue #20275)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from awgit import bodies
from awgit.bodies import blob_sha, dedupe_report


def _tree(tmp_path: Path) -> Path:
    root = tmp_path / "data"
    (root / "a").mkdir(parents=True)
    (root / "b").mkdir()
    big = os.urandom(200_000)
    (root / "a" / "w.bin").write_bytes(big)
    (root / "b" / "w-copy.bin").write_bytes(big)
    # same size, different first byte: rejected by the 64 KiB prefix pass
    (root / "b" / "w-diff.bin").write_bytes(bytes([big[0] ^ 1]) + big[1:])
    # same size, same prefix, different last byte: only the full hash rejects it
    (root / "b" / "w-tail.bin").write_bytes(big[:-1] + bytes([big[-1] ^ 1]))
    (root / "a" / "small.txt").write_bytes(b"x" * 10)
    (root / "b" / "small.txt").write_bytes(b"x" * 10)
    (root / "a" / "unique.bin").write_bytes(os.urandom(12_345))
    (root / ".git").mkdir()
    (root / ".git" / "w.bin").write_bytes(big)  # git internals never counted
    return root


def test_finds_duplicates_and_matches_blob_sha(tmp_path: Path) -> None:
    root = _tree(tmp_path)
    rep = dedupe_report([root])
    assert rep["partial"] is False
    assert rep["groups"] == 2  # w.bin pair + small.txt pair
    assert rep["duplicate_files"] == 2
    assert rep["wasted_bytes"] == 200_000 + 10
    data = (root / "a" / "w.bin").read_bytes()
    assert bodies._file_sha(root / "a" / "w.bin", len(data)) == blob_sha(data)


def test_min_size_floor_skips_small_files(tmp_path: Path) -> None:
    rep = dedupe_report([_tree(tmp_path)], min_size=1024)
    assert rep["groups"] == 1
    assert rep["wasted_bytes"] == 200_000


def test_unique_sizes_are_never_read(tmp_path: Path, monkeypatch) -> None:
    root = _tree(tmp_path)
    read: list = []
    real = bodies._hash_file
    monkeypatch.setattr(bodies, "_hash_file",
                        lambda p, s, d=None: read.append(Path(p).name) or real(p, s, d))
    dedupe_report([root])
    assert "unique.bin" not in read
    assert "w-diff.bin" not in read  # prefix differs -> no full hash needed
    assert "w-tail.bin" in read  # prefix collides -> full hash decides


def test_zero_budget_returns_partial_and_resumes(tmp_path: Path) -> None:
    root = _tree(tmp_path)
    state = tmp_path / "state.json"
    rep = dedupe_report([root], budget_s=0, state_path=state)
    assert rep["partial"] is True and rep["walk_complete"] is False
    assert state.exists()
    rep = dedupe_report([root], budget_s=60, state_path=state)
    assert rep["partial"] is False
    assert rep["wasted_bytes"] == 200_000 + 10


def test_cache_skips_unchanged_files(tmp_path: Path) -> None:
    root = _tree(tmp_path)
    state = tmp_path / "state.json"
    first = dedupe_report([root], state_path=state)
    second = dedupe_report([root], state_path=state)
    assert first["files_hashed"] > 0 and first["cache_hits"] == 0
    assert second["files_hashed"] == 0
    assert second["cache_hits"] == first["files_hashed"]
    assert second["wasted_bytes"] == first["wasted_bytes"]


def test_budget_runs_out_during_hashing_then_resumes(tmp_path: Path, monkeypatch) -> None:
    """The walk finishes; the budget ends mid-hashing; the next run completes."""
    root = _tree(tmp_path)
    state = tmp_path / "state.json"
    clock = {"skew": 0.0}
    real_mono = bodies.time.monotonic
    real_hash = bodies._hash_file

    class _T:
        @staticmethod
        def monotonic() -> float:
            return real_mono() + clock["skew"]

    def slow_hash(p, s, d=None):
        clock["skew"] += 1.0  # every full hash "costs" one second
        return real_hash(p, s, d)

    monkeypatch.setattr(bodies, "time", _T)
    monkeypatch.setattr(bodies, "_hash_file", slow_hash)
    rep = dedupe_report([root], budget_s=1.5, state_path=state)
    assert rep["walk_complete"] is True
    assert rep["partial"] is True
    assert 1 <= rep["files_hashed"] < 5
    saved = json.loads(state.read_text(encoding="utf-8"))
    assert saved["pending"] == []  # resume point: walk done, hashing left
    assert saved["inventory"]
    first_hashed = rep["files_hashed"]

    rep = dedupe_report([root], budget_s=None, state_path=state)
    assert rep["partial"] is False
    assert rep["cache_hits"] == first_hashed  # nothing hashed twice
    assert rep["wasted_bytes"] == 200_000 + 10


def test_cache_survives_a_walk_spanning_runs(tmp_path: Path) -> None:
    root = _tree(tmp_path)
    state = tmp_path / "state.json"
    first = dedupe_report([root], state_path=state)
    assert first["files_hashed"] > 0
    # A new pass whose walk runs out of budget at once: inventory is empty.
    rep = dedupe_report([root], budget_s=0, state_path=state)
    assert rep["walk_complete"] is False
    assert json.loads(state.read_text(encoding="utf-8"))["shas"]
    rep = dedupe_report([root], state_path=state)
    assert rep["files_hashed"] == 0
    assert rep["cache_hits"] == first["files_hashed"]


def test_file_that_cannot_fit_any_budget_is_skipped(tmp_path: Path) -> None:
    root = _tree(tmp_path)
    state = tmp_path / "state.json"
    # Measured throughput of 1 byte/s: the 200 kB files need 200000 s.
    state.write_text(json.dumps({"version": 1, "bps": 1.0}), encoding="utf-8")
    rep = dedupe_report([root], budget_s=60, state_path=state)
    assert rep["partial"] is False
    assert rep["skipped_too_large"] == 3  # w, w-copy, w-tail (w-diff: prefix)
    assert rep["skipped_too_large_bytes"] == 600_000
    assert rep["wasted_bytes"] == 10  # small.txt pair still found


def test_checkpoint_keeps_hashes_when_killed(tmp_path: Path, monkeypatch) -> None:
    root = _tree(tmp_path)
    state = tmp_path / "state.json"
    real_hash = bodies._hash_file
    calls = {"n": 0}

    class KilledError(Exception):
        pass

    def dying_hash(p, s, d=None):
        calls["n"] += 1
        if calls["n"] == 3:
            raise KilledError  # the executor timeout, mid-run
        return real_hash(p, s, d)

    monkeypatch.setattr(bodies, "_CHECKPOINT_S", 0.0)
    monkeypatch.setattr(bodies, "_hash_file", dying_hash)
    with pytest.raises(KilledError):
        dedupe_report([root], state_path=state)
    saved = json.loads(state.read_text(encoding="utf-8"))
    assert len(saved["shas"]) == 2
    assert saved["pending"] == []


def test_hard_links_are_not_waste(tmp_path: Path) -> None:
    root = tmp_path / "d"
    root.mkdir()
    (root / "x.bin").write_bytes(os.urandom(5000))
    try:
        os.link(root / "x.bin", root / "y.bin")
    except OSError:
        pytest.xfail("filesystem without hard links")
    with os.scandir(root) as it:
        if any(e.stat(follow_symlinks=False).st_ino == 0 for e in it):
            pytest.xfail("scandir reports no inode numbers here (Windows)")
    rep = dedupe_report([root])
    assert rep["wasted_bytes"] == 0


def test_corrupt_state_is_a_cold_start(tmp_path: Path) -> None:
    root = _tree(tmp_path)
    state = tmp_path / "state.json"
    state.write_text("{not json", encoding="utf-8")
    rep = dedupe_report([root], state_path=state)
    assert rep["partial"] is False and rep["groups"] == 2
