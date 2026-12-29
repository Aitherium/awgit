"""Refuse to merge a pull request nobody verified and nobody reviewed.

Measured 2026-11-12: 126 pull requests merged in one day; of 20 sampled, all 20
had cancelled checks and 0 reviews. The hosted runners could not answer (about
206 runs queued, the oldest about 25 hours), so sessions merged on a local test
run that nothing recorded. A merge that leaves no evidence is indistinguishable
from a merge that skipped the checks.

The guard asks GitHub two questions about the pull request's HEAD commit:

1. **Was it verified?** Either the commit status ``local-verify`` is ``success``
   (posted by whatever verifies a pull request on your own machines), or the
   hosted check runs passed: every run completed, none failed, none was
   cancelled, at least one succeeded. Only a ``local-verify`` that is
   ``failure`` refuses the merge whatever the hosted checks say. ``error`` and
   ``pending`` mean the local lane could not judge that pull request (a tree it
   has no suite for, a run still going) — that is not a verdict, so the hosted
   checks are asked instead. ``allow_hosted_on_error`` was the stack-landing
   (``awgit pr land``) opt-in for exactly that fall-through before every caller
   got it; the parameter is kept for its callers and no longer changes a verdict.
2. **Was it reviewed?** Either a GitHub review exists for that same commit, or a
   local review record exists for it: a JSON file at ``review_record_path()``
   with ``head_sha`` and ``verdict``. Findings are graded blocker / major /
   minor / nit, and only a VERIFIED BLOCKER refuses the merge (a GitHub review
   that requests changes refuses too). A finding adjudication never answered
   (``confirmations`` starting ``not checked``, or ``unconfirmed``) is recorded
   and printed but never enforced: nothing checked it. A record that says the
   reviewer could not judge does not count, and neither does a PARTIAL one (some
   chunk was not reviewed, for example the model's connection dropped): rerun the
   review, which retries only the missing chunks. When no record exists for the
   head, a record whose ``patch_id`` is the head's own diff (the same change,
   re-based) is used; its verdict is reused only because the patch is identical,
   and the record's own ``head_sha`` is kept so a review of other code can never
   be read as this head's. The COMMENT review the local tool posts mirrors its
   record and is not counted as a second, independent review.

A repository tells its contributors HOW to get both by listing the commands in
``.github/merge-guard-hints.txt`` (one per line, ``{pr}`` is replaced); the
guard prints them with every refusal.

Anything the guard cannot read is a refusal, never a pass.

The owner can override with a reason. An override needs an interactive
terminal (an agent's shell has none), is appended to
``~/.aither/merge-guard/overrides.jsonl`` and is posted on the commit as the
status ``merge-guard`` so it is visible on the pull request.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

VERIFY_CONTEXT = "local-verify"
OVERRIDE_CONTEXT = "merge-guard"

#: Check-run conclusions that mean "this did not pass".
BAD_CONCLUSIONS = frozenset({"failure", "cancelled", "timed_out", "action_required",
                             "startup_failure", "stale"})
#: Review verdicts in a local record that are NOT a review.
UNJUDGED_VERDICTS = frozenset({"", "could-not-judge", "dead", "error"})
#: Finding severities that refuse a merge: `blocker`, and `critical`, its name on the
#: scale records used before 2026-11-13. MUST agree with lib/quality/bounded_review
#: (BLOCKING after normalize_severity); a test pins the two.
BLOCKING_SEVERITIES = frozenset({"blocker", "critical"})
#: How the COMMENT review posted by pr_local_review.py begins. Such a review mirrors
#: the local record; counting it as well would let a partial review through.
LOCAL_REVIEW_MARK = "### Local review of"

EXIT_OK, EXIT_REFUSED, EXIT_DEAD = 0, 1, 2

Runner = Callable[[list], "tuple[int, str, str]"]


def _run(argv: list) -> "tuple[int, str, str]":
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=120,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except FileNotFoundError as exc:
        return 127, "", str(exc)
    except subprocess.TimeoutExpired:
        return 124, "", "timed out after 120s"
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def state_dir() -> Path:
    return Path(os.environ.get("AITHER_HOME") or (Path.home() / ".aither"))


def review_record_path(repo: str, number: int, head_sha: str) -> Path:
    """Where pr_local_review.py records a review of one head commit."""
    return (state_dir() / "local-review" / repo.replace("/", "__")
            / f"pr{number}-{head_sha}.json")


def patch_id(diff_text: str) -> str:
    """A fingerprint of the CHANGE a diff makes: its added and removed lines only,
    the rule ``git patch-id --stable`` follows. A rebase or a develop merge moves
    the base commit but not these lines, so an unchanged diff keeps one fingerprint.
    MUST agree with pr_local_review.patch_id (a test pins the two)."""
    keep = []
    for line in (diff_text or "").splitlines():
        if line[:1] in ("+", "-") and not line.startswith(("+++", "---")):
            keep.append(line[1:].rstrip())
    return hashlib.sha256("\n".join(keep).encode("utf-8", "replace")).hexdigest()[:16]


@dataclass
class Facts:
    """What GitHub (and this machine) say about one pull request head."""

    repo: str
    number: int
    head_sha: str = ""
    state: str = ""
    statuses: list = field(default_factory=list)      # [{context, state}]
    check_runs: list = field(default_factory=list)    # [{name, status, conclusion}]
    reviews: list = field(default_factory=list)       # [{state, commit_id, user}]
    local_review: Optional[dict] = None
    #: True when `local_review` was found by patch-id for a different head: the same
    #: change, re-based. The record's own head_sha is kept in `local_review_sha`.
    patch_matched: bool = False
    local_review_sha: str = ""
    errors: list = field(default_factory=list)        # what could not be read


@dataclass
class Decision:
    allowed: bool
    dead: bool
    verified_by: str
    reviewed_by: str
    reasons: list

    @property
    def exit_code(self) -> int:
        if self.allowed:
            return EXIT_OK
        return EXIT_DEAD if self.dead else EXIT_REFUSED


def _json_lines(text: str) -> list:
    out = []
    for line in text.splitlines():
        line = line.strip()
        if line:
            out.append(json.loads(line))
    return out


def _read_record(path: Path, facts: Facts) -> Optional[dict]:
    """The local review record at `path`, or None (recording why it was unreadable)."""
    if not path.is_file():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        facts.errors.append(f"local review record unreadable: {exc}")
        return None
    if not isinstance(doc, dict):
        facts.errors.append("local review record is not a JSON object")
        return None
    return doc


def _review_by_patch(repo: str, number: int, record: Path,
                     run: Runner, facts: Facts) -> Optional[dict]:
    """An earlier record for this PR whose patch-id is the head's: the same diff
    re-based onto a new base. Only consulted when no record exists for this exact
    head, and only when sibling records exist at all. Its verdict is reused ONLY
    because the change is byte-identical; the record's own head_sha is kept, so the
    guard never presents a review of different code as this head's."""
    siblings = [p for p in record.parent.glob(f"pr{number}-*.json") if p != record]
    if not siblings:
        return None
    code, diff, _err = run(["gh", "pr", "diff", str(number), "-R", repo])
    if code != 0 or not diff.strip():
        return None
    want = patch_id(diff)
    for path in sorted(siblings, key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if (isinstance(doc, dict) and doc.get("head_sha")
                and doc.get("patch_id") == want):
            facts.local_review_sha = str(doc["head_sha"])
            return doc
    return None


def fetch(repo: str, number: int, run: Runner = _run) -> Facts:
    """Read the head commit, its statuses, its check runs and the PR's reviews."""
    facts = Facts(repo=repo, number=number)
    code, out, err = run(["gh", "api", f"repos/{repo}/pulls/{number}",
                          "--jq", "{sha: .head.sha, state: .state}"])
    if code != 0:
        facts.errors.append(f"pull request unreadable: {err.strip() or code}")
        return facts
    try:
        head = json.loads(out)
        facts.head_sha, facts.state = str(head["sha"]), str(head["state"])
    except (ValueError, KeyError, TypeError) as exc:
        facts.errors.append(f"pull request answer unparseable: {exc}")
        return facts
    sha = facts.head_sha
    for label, argv, target in (
        ("commit statuses",
         ["gh", "api", f"repos/{repo}/commits/{sha}/status", "--paginate",
          "--jq", ".statuses[] | {context, state}"], "statuses"),
        ("check runs",
         ["gh", "api", f"repos/{repo}/commits/{sha}/check-runs?per_page=100",
          "--paginate", "--jq", ".check_runs[] | {name, status, conclusion}"],
         "check_runs"),
        ("reviews",
         ["gh", "api", f"repos/{repo}/pulls/{number}/reviews?per_page=100",
          "--paginate",
          "--jq", ".[] | {state, commit_id, user: .user.login, local: ((.body // \"\") "
                  f"| startswith(\"{LOCAL_REVIEW_MARK}\"))}}"], "reviews"),
    ):
        code, out, err = run(argv)
        if code != 0:
            facts.errors.append(f"{label} unreadable: {err.strip() or code}")
            continue
        try:
            setattr(facts, target, _json_lines(out))
        except ValueError as exc:
            facts.errors.append(f"{label} unparseable: {exc}")
    record = review_record_path(repo, number, sha)
    facts.local_review = _read_record(record, facts)
    if facts.local_review is None and not facts.errors:
        facts.local_review = _review_by_patch(repo, number, record, run, facts)
        facts.patch_matched = facts.local_review is not None
    return facts


def _verification(facts: Facts, allow_hosted_on_error: bool = False) -> "tuple[str, list]":
    """('' or what verified it, reasons it is not verified).

    `allow_hosted_on_error` is kept for its callers (stack landing, `awgit pr
    land`): it was the opt-in that let a `local-verify` of `error` fall through
    to the hosted checks. Every caller gets that fall-through now — `error` and
    `pending` mean the lane could not judge, not a verdict — so the parameter no
    longer changes the outcome. `failure` still refuses on its own.
    """
    local = [s for s in facts.statuses if s.get("context") == VERIFY_CONTEXT]
    state = str(local[0].get("state") or "") if local else ""
    if state == "success":
        return VERIFY_CONTEXT, []
    if state == "failure":
        return "", [f"{VERIFY_CONTEXT} on {facts.head_sha[:10]} is failure, not success"]
    # `error` and `pending` are the lane saying it COULD NOT JUDGE this pull
    # request (a tree with no suite it can run, a verify still going), not a
    # verdict on the change. Measured 2026-11-18: media-forge refused to merge
    # PR 323 because a requirements.txt-only pytest repo left this status at
    # `error`, although every hosted check passed and a review was recorded.
    # Only `failure` refuses on its own; anything else asks the hosted checks.
    unjudged = (f"{VERIFY_CONTEXT} on {facts.head_sha[:10]} could not judge "
                f"({state or 'no state'})" if local else f"no {VERIFY_CONTEXT} status")
    runs = facts.check_runs
    if not runs:
        return "", [f"{unjudged} and no hosted check run on {facts.head_sha[:10]}"]
    unfinished = [r for r in runs if r.get("status") != "completed"]
    bad = [r for r in runs if r.get("conclusion") in BAD_CONCLUSIONS]
    passed = [r for r in runs if r.get("conclusion") == "success"]
    if bad or unfinished or not passed:
        parts = []
        if bad:
            names = ", ".join(sorted({f"{r.get('name')}={r.get('conclusion')}"
                                      for r in bad})[:4])
            parts.append(f"{len(bad)} hosted check(s) did not pass ({names})")
        if unfinished:
            parts.append(f"{len(unfinished)} hosted check(s) never finished")
        if not passed:
            parts.append("no hosted check succeeded")
        return "", [f"{unjudged}; " + "; ".join(parts)]
    verified_by = f"hosted checks ({len(passed)} passed)"
    if local:
        verified_by += f"; {unjudged}"     # say WHY the hosted checks decided it
    return verified_by, []


def _unverified(finding: dict) -> bool:
    """A finding adjudication never answered: `not checked` / `unconfirmed`. It is
    kept in the record (and printed) so a rerun can recheck it, but nothing verified
    it, so it must not refuse a merge."""
    if finding.get("unconfirmed"):
        return True
    return str(finding.get("confirmation") or "").strip().lower().startswith("not checked")


def local_blockers(record: dict) -> Optional[int]:
    """How many VERIFIED blocker findings a local review record holds; None when it
    lists no findings to count (an old record: its verdict decides). A blocker whose
    confirmation starts with `not checked` (or that is marked `unconfirmed`) is not
    counted: no check ever confirmed it, so it is recorded and printed, not enforced."""
    findings = record.get("findings")
    if not isinstance(findings, list):
        return None
    return sum(1 for f in findings if isinstance(f, dict)
               and str(f.get("severity") or "").strip().lower() in BLOCKING_SEVERITIES
               and not _unverified(f))


def unverified_blockers(record: dict) -> int:
    """Blockers in the record that no check confirmed (recorded, never enforced)."""
    findings = record.get("findings")
    if not isinstance(findings, list):
        return 0
    return sum(1 for f in findings if isinstance(f, dict)
               and str(f.get("severity") or "").strip().lower() in BLOCKING_SEVERITIES
               and _unverified(f))


def local_partial(record: dict) -> Optional[str]:
    """Why a local review record is not a FULL review, or None when it is."""
    total, done = record.get("chunks_total"), record.get("chunks_reviewed")
    missing = record.get("not_reviewed") or []
    short = isinstance(total, int) and isinstance(done, int) and done < total
    flagged = str(record.get("verdict") or "").lower() == "partial" or bool(record.get("partial"))
    if not (flagged or short or missing):
        return None
    count = len(missing) if missing else ((total - done) if short else "some")
    return (f"the local review is PARTIAL ({count} chunk(s) not fully reviewed"
            + (f" of {total}" if isinstance(total, int) else "") + "); a partial review "
            "is not a review. Run the review again: it retries only those chunks")


def _local_review(facts: Facts) -> "tuple[str, list]":
    record = facts.local_review
    if record is None:
        return "", []
    verdict = str(record.get("verdict") or "").lower()
    if record.get("head_sha") != facts.head_sha and not facts.patch_matched:
        return "", ["the local review record is for another commit"]
    if verdict in UNJUDGED_VERDICTS:
        return "", [f"the local review could not judge ({verdict or 'no verdict'})"]
    blockers = local_blockers(record)
    if blockers:
        return "", [f"the local review found {blockers} blocker(s)"]
    if blockers is None and verdict == "changes-requested":
        return "", ["the local review found blocking problems"]
    partial = local_partial(record)
    if partial:
        return "", [partial]
    counts = record.get("severity_counts")
    graded = (", ".join(f"{n} {k}" for k, n in counts.items() if n)
              if isinstance(counts, dict) else "")
    at = ""
    if facts.patch_matched and facts.local_review_sha:
        at = f" of the same patch at {facts.local_review_sha[:10]}"
    line = (f"local review ({verdict}, {record.get('findings_count', '?')} finding(s)"
            + (f": {graded}" if graded else "") + ", no blocker" + at + ")")
    unchecked = unverified_blockers(record)
    if unchecked:
        line += (f"; {unchecked} unverified blocker(s) recorded, not counted "
                 "(a rerun rechecks them)")
    return line, []


def _review(facts: Facts) -> "tuple[str, list]":
    on_head = [r for r in facts.reviews if r.get("commit_id") == facts.head_sha]
    latest: dict = {}
    for review in on_head:                       # the API lists oldest first
        if review.get("local") and review.get("state") == "COMMENTED":
            continue                             # mirrors the local record, judged below
        latest[str(review.get("user") or "")] = str(review.get("state") or "")
    blocking = sorted(u for u, s in latest.items() if s == "CHANGES_REQUESTED")
    if blocking:
        return "", ["changes requested on this commit by " + ", ".join(blocking)]
    # A blocker the local review found on THIS head refuses even beside a GitHub
    # approval or comment: checked before any GitHub review can be counted.
    record = facts.local_review
    found = local_blockers(record) if record is not None and (
        record.get("head_sha") == facts.head_sha or facts.patch_matched) else None
    if found:
        return "", [f"the local review found {found} blocker(s)"]
    counted = sorted(u for u, s in latest.items() if s in ("APPROVED", "COMMENTED"))
    if counted:
        return "GitHub review by " + ", ".join(counted), []
    if record is not None:
        return _local_review(facts)
    stale = len(facts.reviews) - len(on_head)
    hint = f" ({stale} review(s) are for an older commit)" if stale else ""
    return "", [f"no review recorded for {facts.head_sha[:10]}{hint}"]


def evaluate(facts: Facts, allow_hosted_on_error: bool = False) -> Decision:
    """Pure: the same facts always give the same decision."""
    if facts.errors:
        return Decision(False, True, "", "",
                        ["could not judge: " + e for e in facts.errors])
    if not facts.head_sha:
        return Decision(False, True, "", "", ["could not judge: no head commit"])
    verified_by, why_v = _verification(facts, allow_hosted_on_error)
    reviewed_by, why_r = _review(facts)
    reasons = why_v + why_r
    return Decision(not reasons, False, verified_by, reviewed_by, reasons)


def blocking_reasons(facts: Facts, allow_hosted_on_error: bool = False) -> "tuple[list, list]":
    """(verification reasons, review reasons) — so a caller can tell whether a
    missing REVIEW is the only thing standing in the way and run the reviewer,
    without re-implementing either half of the guard."""
    return (_verification(facts, allow_hosted_on_error)[1], _review(facts)[1])


HINTS_FILE = ".github/merge-guard-hints.txt"


def load_hints(run: Runner = _run) -> list:
    """The repository's own "how to get verified" lines, or [] when it has none."""
    code, out, _ = run(["git", "rev-parse", "--show-toplevel"])
    if code != 0 or not out.strip():
        return []
    path = Path(out.strip()) / HINTS_FILE
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    return [ln.strip() for ln in text.splitlines()
            if ln.strip() and not ln.lstrip().startswith("#")][:8]


def explain(facts: Facts, decision: Decision, hints: Optional[list] = None) -> str:
    """The refusal (or pass) as the lines an agent should read."""
    head = facts.head_sha[:10] or "?"
    if decision.allowed:
        return (f"merge guard: PR #{facts.number} @ {head} verified by "
                f"{decision.verified_by}; reviewed by {decision.reviewed_by}")
    lines = [f"merge guard: REFUSING to merge PR #{facts.number} @ {head}"]
    lines += [f"  - {reason}" for reason in decision.reasons]
    lines += ["  " + hint.replace("{pr}", str(facts.number)) for hint in (hints or [])]
    lines += [
        f"  Needed on the head commit: a `{VERIFY_CONTEXT}` status that is success "
        "(or passing hosted checks) AND a recorded review.",
        "  A local test run nobody recorded is not verification. Only the owner "
        "may pass --owner-override \"<reason>\" (interactive terminal).",
    ]
    return "\n".join(lines)


def record_override(facts: Facts, decision: Decision, reason: str, *,
                    run: Runner = _run, is_tty: Optional[bool] = None,
                    confirm: Optional[Callable[[str], str]] = None,
                    who: str = "") -> "tuple[bool, str]":
    """Log an owner override. (ok, message). Never silent, never from an agent shell."""
    reason = " ".join(str(reason or "").split())
    if len(reason) < 10:
        return False, "an override needs a real reason (10+ characters)"
    if not facts.head_sha:
        return False, "cannot override: the head commit is unknown"
    # Both streams: on Windows the NUL device reports isatty() True, so a shell
    # run with `< NUL` would pass a stdin-only test (measured 2026-11-12).
    tty = (sys.stdin.isatty() and sys.stdout.isatty()) if is_tty is None else is_tty
    if not tty:
        return False, ("an override needs an interactive terminal: it is the "
                       "owner's decision, and an agent session has none")
    ask = confirm or input
    try:
        typed = ask(f"Override the merge guard for PR #{facts.number}? "
                    f"Type the PR number to confirm: ")
    except (EOFError, KeyboardInterrupt):
        typed = ""
    if str(typed).strip() != str(facts.number):
        return False, "override not confirmed"
    if not who:
        code, out, _ = run(["gh", "api", "user", "--jq", ".login"])
        who = out.strip() if code == 0 and out.strip() else "unknown"
    entry = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
             "repo": facts.repo, "pr": facts.number, "head_sha": facts.head_sha,
             "by": who, "reason": reason, "refused_for": decision.reasons}
    log = state_dir() / "merge-guard" / "overrides.jsonl"
    try:
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, sort_keys=True) + "\n")
    except OSError as exc:
        return False, f"override refused: could not write the log ({exc})"
    description = f"OVERRIDDEN by {who}: {reason}"[:140]
    code, _, err = run(["gh", "api", "-X", "POST",
                        f"repos/{facts.repo}/statuses/{facts.head_sha}",
                        "-f", "state=error", "-f", f"context={OVERRIDE_CONTEXT}",
                        "-f", f"description={description}"])
    posted = "posted on the commit" if code == 0 else \
        f"NOT posted on the commit ({err.strip()[:120] or code})"
    return True, f"override logged to {log} and {posted}"


def split_override(rest: list) -> "tuple[list, Optional[str]]":
    """Pull ``--owner-override <reason>`` out of forwarded gh arguments."""
    out, reason, i = [], None, 0
    while i < len(rest):
        arg = rest[i]
        if arg == "--owner-override":
            reason = rest[i + 1] if i + 1 < len(rest) else ""
            i += 2
            continue
        if arg.startswith("--owner-override="):
            reason = arg.split("=", 1)[1]
            i += 1
            continue
        out.append(arg)
        i += 1
    return out, reason


def pr_number_from(rest: list, run: Runner = _run) -> Optional[int]:
    """The PR a forwarded ``gh pr merge`` names, or the current branch's."""
    takes_value = {"-R", "--repo", "-b", "--body", "-F", "--body-file", "-t",
                   "--subject", "--match-head-commit", "-A", "--author-email"}
    skip = False
    for arg in rest:
        if skip:
            skip = False
            continue
        if arg in takes_value:
            skip = True
            continue
        if arg.isdigit():
            return int(arg)
        if "/pull/" in arg:
            tail = arg.rstrip("/").rsplit("/pull/", 1)[1].split("/")[0]
            if tail.isdigit():
                return int(tail)
    code, out, _ = run(["gh", "pr", "view", "--json", "number", "--jq", ".number"])
    return int(out.strip()) if code == 0 and out.strip().isdigit() else None


def repo_from(rest: list, run: Runner = _run) -> Optional[str]:
    for i, arg in enumerate(rest):
        if arg in ("-R", "--repo") and i + 1 < len(rest):
            return rest[i + 1]
        if arg.startswith("--repo="):
            return arg.split("=", 1)[1]
    code, out, _ = run(["gh", "repo", "view", "--json", "nameWithOwner",
                        "--jq", ".nameWithOwner"])
    return out.strip() if code == 0 and out.strip() else None


def guard(repo: str, number: int, override_reason: Optional[str] = None, *,
          run: Runner = _run, is_tty: Optional[bool] = None,
          confirm: Optional[Callable[[str], str]] = None,
          allow_hosted_on_error: bool = False,
          out=None) -> int:
    """0 = merge may proceed. 1 = refused. 2 = could not judge (also a refusal)."""
    out = out or sys.stderr
    facts = fetch(repo, number, run)
    decision = evaluate(facts, allow_hosted_on_error)
    print(explain(facts, decision, None if decision.allowed else load_hints(run)),
          file=out)
    if decision.allowed:
        return EXIT_OK
    if override_reason is None:
        return decision.exit_code
    ok, message = record_override(facts, decision, override_reason, run=run,
                                  is_tty=is_tty, confirm=confirm)
    print(f"merge guard: {message}", file=out)
    return EXIT_OK if ok else decision.exit_code


def main(argv: Optional[list] = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(
        prog="awgit-merge-guard",
        description="May this pull request be merged? Exit 0 yes, 1 refused, "
                    "2 could not judge.")
    ap.add_argument("number", type=int)
    ap.add_argument("--repo", default="")
    ap.add_argument("--owner-override", dest="override", default=None, metavar="REASON")
    args = ap.parse_args(argv)
    repo = args.repo or repo_from([]) or ""
    if not repo:
        print("merge guard: could not tell which repository this is; pass --repo",
              file=sys.stderr)
        return EXIT_DEAD
    return guard(repo, args.number, args.override)


if __name__ == "__main__":
    sys.exit(main())
