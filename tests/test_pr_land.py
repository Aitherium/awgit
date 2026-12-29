"""The stack-landing plan: ordering, the retarget set, and the hard stop.

These are pure-function tests — no network, no gh — because the expensive
mistake (landing a child into a parent's dead branch, PST001) is made in the
PLAN, long before a merge is attempted. The executor talks to GitHub and is
exercised by `awgit pr land --dry-run` in use.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from awgit import (
    land,  # noqa: E402
    mergeguard,  # noqa: E402
)


def ref(number: int, base: str, head: str, **kw) -> land.PrRef:
    kw.setdefault("title", f"PR {number}")
    return land.PrRef(number=number, base=base, head=head, **kw)


def by_number(*refs: land.PrRef) -> dict:
    return {r.number: r for r in refs}


# ── the linear case ──────────────────────────────────────────────────────

def test_linear_chain_lands_bottom_up_and_retargets_children():
    prs = by_number(
        ref(1, "develop", "b1"),
        ref(2, "b1", "b2"),
        ref(3, "b2", "b3"),
    )
    plan = land.plan(3, prs)
    assert plan.problem == ""
    assert plan.trunk == "develop"
    assert plan.root == 1
    assert [s.pr.number for s in plan.steps] == [1, 2, 3]
    # The root already sits on the trunk; every child is retargeted onto it.
    assert [s.retarget_base for s in plan.steps] == ["", "develop", "develop"]


# ── the branching tree from the dark-matters stack ───────────────────────

DARK = frozenset({44, 46, 68, 69, 71, 74})


def dark_matter_prs() -> dict:
    return by_number(
        ref(44, "feat/aeon-living-world", "feat/aither-v2-default-avatar"),
        ref(46, "feat/aither-v2-default-avatar", "feat/character-creator", is_draft=True),
        ref(68, "feat/character-creator", "feat/vrm-avatar-loading"),
        ref(69, "feat/aither-v2-default-avatar", "feat/default-avatar-runtime"),
        ref(71, "feat/default-avatar-runtime", "feat/creator-fixes"),
        ref(74, "feat/creator-fixes", "feat/cold-open"),
    )


def test_tree_landing_reaches_siblings_not_just_the_base_chain():
    plan = land.plan(71, dark_matter_prs())
    numbers = [s.pr.number for s in plan.steps]
    assert set(numbers) == DARK
    assert numbers[0] == 44, "the root must land first"
    assert plan.trunk == "feat/aeon-living-world"
    # #68 is on #46, a SIBLING branch of the walked #71 chain, and still lands.
    assert 46 in numbers and 68 in numbers


def test_every_parent_lands_before_every_child():
    plan = land.plan(71, dark_matter_prs())
    seen = set()
    for step in plan.steps:
        parent = next((s for s in plan.steps if s.pr.head == step.pr.base), None)
        if parent is not None:
            assert parent.pr.number in seen, (
                f"#{step.pr.number} would land before its parent #{parent.pr.number}")
        seen.add(step.pr.number)


def test_retargets_point_at_the_trunk_not_a_dead_branch():
    plan = land.plan(71, dark_matter_prs())
    for step in plan.steps:
        if step.pr.base != plan.trunk:
            assert step.retarget_base == plan.trunk, step.pr.number
        else:
            assert step.retarget_base == ""


# ── exclude is a hard stop, with a retarget for what stays behind ────────

def test_exclude_stops_before_the_pr_and_retargets_it():
    plan = land.plan(71, dark_matter_prs(), exclude={74})
    numbers = [s.pr.number for s in plan.steps]
    assert 74 not in numbers
    assert set(numbers) == DARK - {74}
    assert [s.pr.number for s in plan.excluded] == [74]
    # #74's parent #71 landed, so #74 is pointed at the trunk and left open.
    assert plan.excluded[0].retarget_base == "feat/aeon-living-world"
    assert plan.excluded[0].merge is False


def test_excluding_a_mid_stack_pr_lands_what_is_beneath_it_only():
    # Exclude the TOP (#71): order is 44,46,69,68,71,74, so everything below
    # #71 lands and the run stops before #71 (and therefore #74).
    plan = land.plan(71, dark_matter_prs(), exclude={71})
    assert [s.pr.number for s in plan.steps] == [44, 46, 69, 68]
    assert [s.pr.number for s in plan.excluded] == [71]
    # #71's parent #69 landed, so #71 is retargeted onto the trunk, not merged.
    assert plan.excluded[0].retarget_base == "feat/aeon-living-world"
    assert plan.excluded[0].merge is False


# ── refusals the planner can see ─────────────────────────────────────────

def test_top_missing_from_open_prs_is_a_problem_not_an_empty_plan():
    plan = land.plan(999, dark_matter_prs())
    assert plan.problem and "999" in plan.problem
    assert plan.steps == []


def test_a_cycle_is_reported_rather_than_walked_forever():
    prs = by_number(
        ref(1, "b2", "b1"),
        ref(2, "b1", "b2"),
    )
    plan = land.plan(1, prs)
    assert plan.problem and "loops" in plan.problem


def test_closed_pr_is_refused_not_silently_landed():
    prs = by_number(
        ref(1, "develop", "b1", state="CLOSED"),
        ref(2, "b1", "b2"),
    )
    plan = land.plan(2, prs)
    assert plan.steps[0].action == "refuse-closed"
    assert plan.steps[0].merge is False


# ── rendering ────────────────────────────────────────────────────────────

def test_dry_run_render_shows_the_stop_and_the_retarget():
    plan = land.plan(71, dark_matter_prs(), exclude={74})
    text = "\n".join(land.render(plan, "merge"))
    assert "STOP before" in text and "#74" in text
    assert "-> feat/aeon-living-world" in text
    assert "method=merge" in text


# ── the guard opt-in land relies on, and its strict default ──────────────

def _facts(statuses, checks, reviews):
    return mergeguard.Facts(
        repo="A/B", number=1, head_sha="a" * 40, state="open",
        statuses=statuses, check_runs=checks, reviews=reviews)


GREEN_CHECKS = [{"name": "ci", "status": "completed", "conclusion": "success"}]
REVIEW = {"state": "COMMENTED", "commit_id": "a" * 40, "user": "rev", "local": False}


def test_local_verify_error_falls_back_to_hosted_checks():
    """`error` is the lane saying it could not judge, not a verdict.

    #17945 gave every caller this fall-through, so the opt-in stack landing
    introduced here is a no-op; it is still accepted and still yields the same
    verdict."""
    facts = _facts([{"context": "local-verify", "state": "error"}], GREEN_CHECKS, [REVIEW])
    strict = mergeguard.evaluate(facts)
    assert strict.allowed and "hosted checks" in strict.verified_by
    opted_in = mergeguard.evaluate(facts, allow_hosted_on_error=True)
    assert opted_in.allowed and "hosted checks" in opted_in.verified_by


def test_opt_in_never_outvotes_a_real_failure():
    facts = _facts([{"context": "local-verify", "state": "failure"}], GREEN_CHECKS, [REVIEW])
    for decision in (mergeguard.evaluate(facts),
                     mergeguard.evaluate(facts, allow_hosted_on_error=True)):
        assert not decision.allowed, "hosted checks must not outvote a failure"
