"""Content-addressed body store + disk dedupe index (M6).

The op-log records node bodies by their git-blob SHA — a content address — but
until this module the bytes themselves lived ONLY inside git objects: on this
box, the failing D: drive's ``.git/objects``. ``BodyStore`` materializes them
into ``<data_root>/bodies/<sha[:2]>/<sha>`` so any op can reconstruct a node
body WITHOUT git. Content addressing IS dedupe: identical bodies (across
commits, branches, worktrees, the D:/C:/staging copies) collapse to one blob.

Also provides the disk-level dedupe index: ``scan_tree`` hashes files and
reports identical-content groups — the "things get crazy with all the worktrees
on disk" problem, quantified. ``wasted_bytes`` is what a within-filesystem
hard-link would reclaim; the report is the Phase 6+ stepping stone to actually
reclaiming it.

Drive-failure resilience: unreadable files (0xC0000006 / ENODEV on this box's
failing D:) are skipped, never fatal — the same rule as ``vcs_replay_history``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from awgit.data_root import vcs_data_root
from awgit.oplog import FileLock

logger = logging.getLogger(__name__)


def blob_sha(content: bytes) -> str:
    """Git-blob content address — matches ``git hash-object`` byte-for-byte."""
    return hashlib.sha1(
        b"blob " + str(len(content)).encode() + b"\0" + content
    ).hexdigest()


class BodyStore:
    """Content-addressed store of node bodies (deduped by sha).

    ``put`` is idempotent: storing a body already present is a no-op (the same
    content address returns the same sha and writes nothing). Writes are
    atomic (temp file + ``os.replace``) and fsync'd, serialized by a per-store
    lock so concurrent post-commit captures cannot tear a blob.
    """

    def __init__(self, data_root: Optional[Path] = None) -> None:
        self.data_root = data_root or vcs_data_root()
        self.root = self.data_root / "bodies"

    def _path(self, sha: str) -> Path:
        return self.root / sha[:2] / sha

    def put(self, content: bytes) -> str:
        """Store ``content``, returning its content address. Deduped."""
        sha = blob_sha(content)
        if self._path(sha).exists():
            return sha
        with FileLock(self.data_root / "bodies.lock"):
            path = self._path(sha)
            if path.exists():
                return sha  # another writer beat us to it
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.parent / f".{sha}.tmp"
            with open(tmp, "wb") as f:
                f.write(content)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)  # atomic on POSIX and Windows
        return sha

    def get(self, sha: str) -> Optional[bytes]:
        path = self._path(sha)
        if not path.exists():
            return None
        try:
            return path.read_bytes()
        except OSError:
            return None  # unreadable (failing drive) — caller falls back

    def contains(self, sha: str) -> bool:
        return self._path(sha).exists()

    def stats(self) -> Dict[str, int]:
        if not self.root.exists():
            return {"blobs": 0, "bytes": 0}
        blobs = [p for p in self.root.glob("*/*") if p.is_file()]
        return {
            "blobs": len(blobs),
            "bytes": sum(p.stat().st_size for p in blobs),
        }

    def blob_shas(self) -> set:
        """The set of content addresses currently stored."""
        if not self.root.exists():
            return set()
        return {p.name for p in self.root.glob("*/*") if p.is_file()}

    def gc(self, referenced: set, *, dry_run: bool = True) -> Dict[str, int]:
        """Remove blobs NOT in ``referenced`` (orphans). Never touches a blob
        the op-log references.

        ``referenced`` is the set of body shas the durable op-log names. A blob
        absent from it is an orphan — e.g. a capture process that crashed
        between writing bodies and appending the op. ``dry_run`` (default)
        reports what would be removed without deleting; pass ``dry_run=False``
        to actually reclaim. Shard dirs are pruned when they empty.
        """
        if not self.root.exists():
            return {"removed": 0, "freed": 0}
        candidates = [
            p for p in self.root.glob("*/*")
            if p.is_file() and p.name not in referenced
        ]
        freed = 0
        for p in candidates:
            try:
                freed += p.stat().st_size
            except OSError:
                continue
        if not dry_run:
            for p in candidates:
                try:
                    p.unlink()
                except OSError:
                    continue
            for shard in list(self.root.iterdir()):
                if shard.is_dir() and not any(shard.iterdir()):
                    try:
                        shard.rmdir()
                    except OSError:
                        logger.debug("vcs: could not prune empty shard %s", shard)
        return {"removed": len(candidates), "freed": freed}


def op_referenced_shas(data_root: Optional[Path] = None) -> set:
    """Every body sha the op-log references — the durable truth for GC."""
    from awgit.oplog import OpLog  # lazy: avoid a module-level cycle

    ref: set = set()
    for op in OpLog(data_root=data_root).all_ops():
        for nc in op.node_changes:
            for s in (nc.old_body_sha, nc.new_body_sha):
                if s:
                    ref.add(s)
    return ref


# ── disk dedupe index ─────────────────────────────────────────────────────

def scan_tree(
    root: Path, include: Tuple[str, ...] = ()
) -> Dict[str, List[str]]:
    """Hash every file under ``root`` → ``{sha: [paths]}``.

    ``include`` filters by suffix (e.g. ``(".py",)``); empty = ALL files. The
    disk-dedupe purpose is all files (the space hogs are weights/artifacts, not
    code) — ``include`` is for callers scoping to a language. Files sharing a
    sha are byte-identical — the dedupe index. Unreadable files are skipped
    (failing drive), never fatal.
    """
    index: Dict[str, List[str]] = {}
    for path_s, size, _mtime, _ino in _walk_files([str(root)], None)[0]:
        if include and Path(path_s).suffix not in include:
            continue
        sha = _file_sha(Path(path_s), size)
        if sha is not None:
            index.setdefault(sha, []).append(path_s)
    return index


_CHUNK = 1 << 20
#: Bytes read for the cheap first-pass fingerprint of a same-size candidate.
_PREFIX_BYTES = 64 * 1024
_STATE_VERSION = 1


#: Seconds between state checkpoints during the hashing phase, so an external
#: kill (executor timeout) loses at most this much hashing work.
_CHECKPOINT_S = 15.0


def _hash_file(
    path: Path, size: int, deadline: Optional[float] = None
) -> Tuple[Optional[str], int, bool]:
    """Streamed git-blob sha: ``(sha | None, bytes_read, timed_out)``.

    Never loads the whole file. ``deadline`` (a ``time.monotonic()`` value) is
    checked between 1 MiB chunks, so one huge file cannot outlive the budget:
    the read is abandoned and ``timed_out`` is True. ``size`` is the stat size;
    the header must match ``blob_sha`` exactly, so a file that changed length
    mid-read yields None (skip, never fatal).
    """
    h = hashlib.sha1(b"blob " + str(size).encode() + b"\0")
    read = 0
    try:
        with open(path, "rb") as f:
            while True:
                if deadline is not None and time.monotonic() >= deadline:
                    return None, read, True
                chunk = f.read(_CHUNK)
                if not chunk:
                    break
                read += len(chunk)
                h.update(chunk)
    except OSError:
        return None, read, False  # unreadable (failing drive) — skip, never fatal
    return (h.hexdigest() if read == size else None), read, False


def _file_sha(path: Path, size: int) -> Optional[str]:
    """Streamed git-blob sha of ``path`` with no budget (None = unreadable)."""
    return _hash_file(path, size)[0]


def _prefix_key(path: Path) -> Optional[bytes]:
    try:
        with open(path, "rb") as f:
            return hashlib.sha1(f.read(_PREFIX_BYTES)).digest()
    except OSError:
        return None


def _walk_files(
    pending: List[str], deadline: Optional[float]
) -> Tuple[List[Tuple[str, int, int, Tuple[int, int]]], List[str]]:
    """Stat-only walk: ``([(path, size, mtime_ns, (dev, ino))], dirs_left)``.

    ``os.scandir`` + one ``stat`` per file and NO file reads. Checks
    ``deadline`` (a ``time.monotonic()`` value) before every directory read, so
    the budget bounds the walk too; the directories it did not reach come back
    in ``dirs_left`` for the caller to resume from. ``.git`` is never entered.
    """
    stack = list(pending)
    out: List[Tuple[str, int, int, Tuple[int, int]]] = []
    while stack:
        if deadline is not None and time.monotonic() >= deadline:
            break
        d = stack.pop()
        try:
            it = os.scandir(d)
        except OSError:
            continue  # unreadable dir (failing drive) — skip, never fatal
        with it:
            for e in it:
                try:
                    if e.is_dir(follow_symlinks=False):
                        if e.name != ".git":
                            stack.append(e.path)
                        continue
                    if not e.is_file(follow_symlinks=False):
                        continue
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                out.append((e.path, st.st_size, st.st_mtime_ns,
                            (st.st_dev, st.st_ino)))
    return out, stack


def _load_state(path: Optional[Path]) -> Dict[str, Any]:
    if path is None or not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}  # corrupt/unreadable cache = cold start, never fatal
    if not isinstance(data, dict) or data.get("version") != _STATE_VERSION:
        return {}
    return data


def _save_state(path: Optional[Path], state: Dict[str, Any]) -> None:
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.parent / f".{path.name}.tmp"
        tmp.write_text(json.dumps(state), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        logger.warning("vcs: could not save dedupe state %s: %s", path, exc)


def dedupe_report(
    paths: List[Path],
    *,
    min_size: int = 1,
    budget_s: Optional[float] = None,
    state_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Scan the given trees and report identical-content duplication.

    Returns ``{groups, duplicate_files, wasted_bytes, partial, ...}`` —
    ``wasted_bytes`` is the size of all but the first copy of each group (what
    a within-filesystem hard-link / dedup would reclaim). Files identical
    across TWO trees (D: and C:, say) can't be hard-linked (different
    filesystems) but the report still names them.

    Cost model (issue #20275: 1.9 M files / 128 GB over a 9p link timed out at
    300 s when every file was read and hashed):

      - the walk is ``stat()`` only; files below ``min_size`` are never read;
      - only files sharing an exact size with another file can be duplicates,
        so only same-size groups are read — first a 64 KiB prefix, then a full
        streamed hash for prefix collisions, largest sizes first;
      - paths already hard-linked to one inode count once (no false waste);
      - ``budget_s`` bounds the WHOLE run (walk + hashing). Out of budget, the
        result is returned with ``partial=True`` instead of being killed;
        ``wasted_bytes`` is then a lower bound;
      - a full hash is abandoned between 1 MiB chunks at the deadline; with a
        measured throughput, a file that cannot finish in the time left ends
        the run (the next run starts on it), and one that cannot finish in a
        whole budget is skipped for the pass and counted in
        ``skipped_too_large``;
      - ``state_path`` persists the unfinished walk, the inventory, the
        throughput and a ``path -> (size, mtime_ns, sha)`` cache — checkpointed
        every few seconds while hashing, pruned only when a pass completes — so
        the next run RESUMES and an unchanged file is not re-read.
    """
    started = time.monotonic()
    deadline = None if budget_s is None else started + float(budget_s)
    state = _load_state(state_path)
    shas: Dict[str, List[Any]] = state.get("shas", {})
    inventory: Dict[str, List[Any]] = state.get("inventory", {})
    roots_key = sorted(str(r) for r in paths)
    if state.get("roots") != roots_key or "pending" not in state:
        inventory = {}
        pending = [str(r) for r in paths if r.exists()]
    else:
        pending = list(state["pending"])

    found, pending = _walk_files(pending, deadline)
    for p, size, mtime, ino in found:
        if size >= max(1, min_size):
            inventory[p] = [size, mtime, ino[0], ino[1]]

    # Measured read throughput (bytes/s), carried across runs: it decides
    # whether a full hash can finish in the time left.
    bps: float = float(state.get("bps") or 0.0)

    def _save(pend: Optional[List[str]], inv: Dict[str, List[Any]]) -> None:
        # pend=None = the pass finished: no resume point, the next run walks
        # afresh. Only THEN is the sha cache pruned (to files the finished pass
        # saw): a walk spanning several runs holds only the dirs reached so
        # far, and pruning against that would drop every unvisited file's sha.
        keep = ({p: v for p, v in shas.items() if p in inventory}
                if pend is None else shas)
        st: Dict[str, Any] = {"version": _STATE_VERSION, "roots": roots_key,
                              "inventory": inv, "shas": keep, "bps": bps}
        if pend is not None:
            st["pending"] = pend
        _save_state(state_path, st)

    base: Dict[str, Any] = {"files_considered": len(inventory), "files_hashed": 0,
                            "cache_hits": 0, "walk_complete": not pending,
                            "skipped_too_large": 0, "skipped_too_large_bytes": 0}
    if pending:
        _save(pending, inventory)
        return {"groups": 0, "duplicate_files": 0, "wasted_bytes": 0,
                "partial": True, "elapsed_s": round(time.monotonic() - started, 1),
                **base}

    by_size: Dict[int, List[str]] = {}
    seen_inode: set = set()
    for p, (size, _m, dev, ino) in inventory.items():
        if ino:  # 0 = platform gives no inode (Windows scandir) — no collapse
            if (dev, ino) in seen_inode:
                continue
            seen_inode.add((dev, ino))
        by_size.setdefault(int(size), []).append(p)

    def _over() -> bool:
        return deadline is not None and time.monotonic() >= deadline

    def _cached(p: str, size: int) -> Optional[str]:
        c = shas.get(p)
        if c and c[0] == size and c[1] == inventory[p][1]:
            return str(c[2])
        return None

    groups: Dict[str, List[str]] = {}
    partial = False
    hashed = hits = too_large = too_large_bytes = 0
    read_bytes = 0
    read_s = 0.0
    last_ckpt = time.monotonic()
    for size in sorted((s for s, m in by_size.items() if len(m) > 1),
                       reverse=True):
        if _over():
            partial = True
            break
        members = by_size[size]
        if size > _PREFIX_BYTES and any(_cached(p, size) is None for p in members):
            pref: Dict[bytes, List[str]] = {}
            for p in members:
                if _over():
                    partial = True
                    break
                k = _prefix_key(Path(p))
                if k is not None:
                    pref.setdefault(k, []).append(p)
            if partial:
                break
            members = [p for g in pref.values() if len(g) > 1 for p in g]
        for p in members:
            if _over():
                partial = True
                break
            sha = _cached(p, size)
            if sha is not None:
                hits += 1
            else:
                if bps > 0 and budget_s is not None:
                    need = size / bps
                    if need > float(budget_s):
                        # Cannot finish inside ANY single run: skip it for
                        # this pass (reported) so it never stalls the rest.
                        too_large += 1
                        too_large_bytes += size
                        continue
                    if deadline is not None and need > deadline - time.monotonic():
                        partial = True  # next run starts here with a full budget
                        break
                t0 = time.monotonic()
                sha, nread, timed_out = _hash_file(Path(p), size, deadline)
                read_bytes += nread
                read_s += time.monotonic() - t0
                if read_s > 0.5 and read_bytes:
                    bps = read_bytes / read_s
                if timed_out:
                    partial = True
                    break
                hashed += 1
                if sha is not None:
                    shas[p] = [size, inventory[p][1], sha]
            if sha is not None:
                groups.setdefault(sha, []).append(p)
            if time.monotonic() - last_ckpt >= _CHECKPOINT_S:
                _save([], inventory)  # an external kill keeps these hashes
                last_ckpt = time.monotonic()
        if partial:
            break

    dup = {s: g for s, g in groups.items() if len(g) > 1}
    # A finished pass restarts the walk next run; an unfinished one resumes the
    # hashing over the same inventory (the sha cache makes that cheap).
    if partial:
        _save([], inventory)
    else:
        _save(None, {})
    base.update(files_hashed=hashed, cache_hits=hits,
                skipped_too_large=too_large, skipped_too_large_bytes=too_large_bytes)
    return {
        "groups": len(dup),
        "duplicate_files": sum(len(g) - 1 for g in dup.values()),
        "wasted_bytes": sum((len(g) - 1) * int(inventory[g[0]][0])
                            for g in dup.values()),
        "partial": partial,
        "elapsed_s": round(time.monotonic() - started, 1),
        **base,
    }


# ── reclaim: actually collapse the duplicates ─────────────────────────────

def _repo_root(path: Path) -> Optional[Path]:
    """Nearest ancestor containing a `.git` entry, if any (bounded walk)."""
    cur = path if path.is_dir() else path.parent
    for _ in range(8):
        if (cur / ".git").exists():
            return cur
        if cur.parent == cur:
            break
        cur = cur.parent
    return None


def _tracked_abs_paths(roots: List[Path]) -> Dict[Path, set]:
    """``{repo_root: {absolute tracked path}}`` — one ``git ls-files -z`` per root."""
    out: Dict[Path, set] = {}
    for root in roots:
        try:
            raw = subprocess.run(
                ["git", "ls-files", "-z"], cwd=str(root),
                capture_output=True, check=True,
            ).stdout
        except (OSError, subprocess.CalledProcessError):
            continue
        rels = raw.split(b"\0")
        out[root] = {
            str((root / r.decode("utf-8", "replace")).resolve())
            for r in rels if r
        }
    return out


def reclaim(paths: List[Path], *, dry_run: bool = True) -> Dict[str, int]:
    """Hard-link byte-identical duplicates to one copy per group.

    This is the "actually reclaim the space" half of the dedupe report. Safety:

      - links ONLY within a filesystem (hard links cannot cross ``st_dev`` — D:
        and C: duplicates are reported by ``dedupe_report`` but never linked);
      - git-TRACKED paths are never linked: an editor writing in place would
        silently diverge two paths sharing an inode (the duplicate stops being
        a copy the moment either is edited);
      - ``dry_run`` (default) reports exactly what would be linked; pass
        ``dry_run=False`` to act.

    Linking is atomic: ``os.link`` to a temp name, then ``os.replace`` over the
    duplicate — no window where the path is missing, and the content lives in
    the canonical inode regardless (deleting canonical later keeps the
    hard-linked copies intact).
    """
    candidates: List[Dict[str, object]] = []
    for root in paths:
        if not root.exists():
            continue
        for path in root.rglob("*"):
            if not path.is_file():
                continue
            if ".git" in path.parts:
                continue  # never hash/link git internals (worktrees, submodules)
            try:
                st = path.stat()
            except OSError:
                continue  # unreadable (failing drive) — skip, never fatal
            sha = _file_sha(path, st.st_size)  # streamed: never a whole GGUF in RAM
            if sha is None:
                continue
            candidates.append({
                "path": str(path.resolve()),
                "sha": sha,
                "dev": st.st_dev,
                "size": st.st_size,
            })

    repo_roots = {r for c in candidates if (r := _repo_root(Path(c["path"])))}
    tracked = _tracked_abs_paths(list(repo_roots))

    def is_tracked(p: str) -> bool:
        return any(p in tset for tset in tracked.values())

    groups: Dict[Tuple[str, int], List[Dict[str, object]]] = {}
    skipped_tracked = 0
    for c in candidates:
        if is_tracked(str(c["path"])):
            skipped_tracked += 1
            continue
        groups.setdefault((str(c["sha"]), int(c["dev"])), []).append(c)

    linked = 0
    reclaimed = 0
    group_count = 0
    for _key, members in groups.items():
        if len(members) < 2:
            continue
        group_count += 1
        canonical = str(members[0]["path"])
        for dup in members[1:]:
            dup_path = str(dup["path"])
            if not dry_run:
                tmp = dup_path + ".vcs-linktmp"
                try:
                    os.link(canonical, tmp)
                    os.replace(tmp, dup_path)
                except OSError:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        logger.debug("vcs: could not clean up link temp %s", tmp)
                    continue  # failed to link this one; keep going
            linked += 1
            reclaimed += int(dup["size"])
    return {
        "groups": group_count,
        "linked": linked,
        "reclaimed_bytes": reclaimed,
        "skipped_tracked": skipped_tracked,
    }
