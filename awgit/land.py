"""Land a STACK of dependent pull requests, bottom-up, without losing one.

WHY (measured 2026-09-07, gate `check_pr_stack_targets.py` PST001/PST002):
nine PRs were opened as a stack, each based on the branch below it, and merged
BOTTOM-UP. GitHub does not retarget a stacked PR when its base merges, so eight
of the nine landed in their own base branch instead of the trunk. Every
``gh pr merge`` reported success, every PR showed MERGED, and the trunk gained
one slice out of nine — a set of PASSING signals over work that went nowhere.

Landing a stack is therefore two obligations, in this order:

1. **bottom-up** — a PR may not land before every PR it is based on has landed,
   or it carries work into a branch whose life is over;
2. **retarget before landing** — once a parent lands, every child that was based
   on the parent's HEAD branch is pointed at the trunk FIRST, so its diff is
   computed against what is actually on the trunk.

This module is the PLAN: pure functions over PR records, no network, so the
chain walk, the order and the retarget set can be asserted in a test. The CLI
(``awgit pr land``) executes the plan, and only it talks to GitHub.

**The tree may branch.** A stack is not a list. From one root PR there can be
siblings (``#44 -> {#46 -> #68, #69 -> #71 -> #74}``): #46 and #69 both sit on
#44, and each has its own child. Landing the whole connected stack means every
PR whose base is the HEAD of another PR in the same tree, ordered so a parent
always precedes its children, siblings in a stable order.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional


@dataclass(frozen=True)
class PrRef:
    """One pull request, as the planner needs it. Only GitHub fills these in."""

    number: int
    base: str
    head: str
    title: str = ""
    state: str = "OPEN"
    is_draft: bool = False
    head_sha: str = ""

    def to_dict(self) -> dict:
        return {
            "number": self.number,
            "base": self.base,
            "head": self.head,
            "title": self.title,
            "state": self.state,
            "is_draft": self.is_draft,
            "head_sha": self.head_sha,
        }


@dataclass
class LandStep:
    """One PR in the plan: what to retarget it to, then whether to merge it."""

    pr: PrRef
    retarget_base: str = ""
    merge: bool = True
    action: str = "land"

    def to_dict(self) -> dict:
        return {
            "pr": self.pr.to_dict(),
            "retarget_base": self.retarget_base,
            "merge": self.merge,
            "action": self.action,
        }


@dataclass
class LandPlan:
    """The whole run: land these in order, then stop before `excluded`."""

    trunk: str = ""
    root: int = 0
    steps: List[LandStep] = field(default_factory=list)
    excluded: List[LandStep] = field(default_factory=list)
    problem: str = ""

    def to_dict(self) -> dict:
        return {
            "trunk": self.trunk,
            "root": self.root,
            "steps": [s.to_dict() for s in self.steps],
            "excluded": [s.to_dict() for s in self.excluded],
            "problem": self.problem,
        }


def _by_head(prs: Dict[int, PrRef]) -> Dict[str, PrRef]:
    """HEAD branch -> the PR that owns it. One branch, one PR: the stack rule."""
    return {pr.head: pr for pr in prs.values() if pr.head}


def _walk_to_trunk(top: int, prs: Dict[int, PrRef],
                   by_head: Dict[str, PrRef]) -> "tuple[Optional[List[int]], str]":
    """The chain from `top` down to the root PR, and the trunk its base names.

    A base that names another PR's HEAD is a parent; a base that names nothing
    in the open set is the trunk. A cycle is a corrupt chain, reported rather
    than walked forever.
    """
    if top not in prs:
        return None, f"#{top} is not among the open pull requests"
    chain = [top]
    seen = {top}
    cur = prs[top]
    while cur.base in by_head:
        parent = by_head[cur.base]
        if parent.number in seen:
            return None, f"base chain loops at #{parent.number} ({cur.base})"
        seen.add(parent.number)
        chain.append(parent.number)
        cur = parent
    if not cur.base:
        return None, f"cannot tell the trunk under #{cur.number}: it has no base branch"
    return chain, cur.base


def _descendants(chain: List[int], prs: Dict[int, PrRef],
                 by_head: Dict[str, PrRef], trunk: str) -> "set[int]":
    """Every PR in the same tree, including siblings of the walked chain.

    Seeded with the chain, then grown: any PR whose base is the HEAD of an
    already-included PR is a child. This is what turns a linear walk into the
    whole stack tree — #46/#69 are reached from their parent #44, not from the
    top PR #71.
    """
    included = set(chain)
    heads = {prs[n].head for n in chain if prs[n].head}
    changed = True
    while changed:
        changed = False
        for pr in prs.values():
            if pr.number in included or not pr.base or pr.base == trunk:
                continue
            if pr.base in heads:
                included.add(pr.number)
                if pr.head:
                    heads.add(pr.head)
                changed = True
    return included


def _depth(number: int, prs: Dict[int, PrRef], by_head: Dict[str, PrRef],
           stack: "tuple[int, ...]" = ()) -> int:
    """Hops from the root. Root = 0; a child = parent depth + 1.

    A base that names no PR's HEAD is the trunk, so its owner is a root.
    """
    if number in stack:
        raise ValueError(f"base chain loops at #{number}")
    parent = by_head.get(prs[number].base)
    if parent is None:
        return 0
    return 1 + _depth(parent.number, prs, by_head, stack + (number,))


def plan(top: int, prs: Dict[int, PrRef],
         exclude: "Iterable[int] | None" = None) -> LandPlan:
    """Plan the bottom-up landing of the stack tree containing `top`.

    `exclude` is a hard stop: the run lands everything that precedes the first
    excluded PR, then stops. The excluded PR itself is NOT landed, but it is
    retargeted onto the trunk when its parent is in the landed set, so the
    remaining stack stays valid instead of dangling on a branch that is gone.
    """
    exclude = frozenset(exclude or ())
    by_head = _by_head(prs)
    chain, trunk_or_problem = _walk_to_trunk(top, prs, by_head)
    if chain is None:
        return LandPlan(problem=trunk_or_problem)
    trunk = trunk_or_problem
    root = chain[-1]
    if root in exclude:
        return LandPlan(trunk=trunk, root=root,
                        excluded=[LandStep(prs[root], "", action="excluded")])

    included = _descendants(chain, prs, by_head, trunk)
    try:
        order = sorted(included,
                       key=lambda n: (_depth(n, prs, by_head), n))
    except ValueError as exc:
        return LandPlan(trunk=trunk, root=root, problem=str(exc))

    steps: List[LandStep] = []
    excluded: List[LandStep] = []
    landed_numbers = set()
    for number in order:
        pr = prs[number]
        parent = by_head.get(pr.base)
        parent_in_plan = parent is not None and parent.number in landed_numbers
        retarget = trunk if pr.base != trunk else ""
        if number in exclude:
            # Only retarget what the run has actually landed beneath it: a
            # deeper excluded PR whose parent never landed would be pointed at
            # a trunk it does not yet contain.
            excluded.append(LandStep(pr, trunk if parent_in_plan else "",
                                     merge=False, action="excluded"))
            break
        if pr.state.upper() == "CLOSED":
            # Closed without merging: the chain is broken above it. Keep it in
            # the plan so --dry-run shows where the run would stop, and let the
            # executor refuse rather than land a parentless child.
            steps.append(LandStep(pr, retarget, merge=False,
                                  action="refuse-closed"))
            landed_numbers.add(number)
            continue
        steps.append(LandStep(pr, retarget,
                              merge=(pr.state.upper() != "MERGED"),
                              action="land"))
        landed_numbers.add(number)
    return LandPlan(trunk=trunk, root=root, steps=steps, excluded=excluded)


def render(plan_: LandPlan, method: str = "squash") -> List[str]:
    """The plan as lines a person reads before `--apply`-equivalent execution."""
    if plan_.problem:
        return [f"  !! {plan_.problem}"]
    lines = [f"  stack rooted at #{plan_.root} -> {plan_.trunk}   "
             f"({len(plan_.steps)} PR(s) to land, method={method})"]
    for step in plan_.steps:
        pr = step.pr
        flag = " [draft -> ready]" if pr.is_draft else ""
        if step.retarget_base:
            where = f"base {pr.base} -> {step.retarget_base}"
        else:
            where = f"base {pr.base} (already the trunk)"
        what = {"refuse-closed": "REFUSE (closed)",
                "land": "merge" if step.merge else "already merged"}.get(
                    step.action, step.action)
        lines.append(f"  {what:<18} #{pr.number:<5} {pr.title[:48]}")
        lines.append(f"                     {where}{flag}")
    for step in plan_.excluded:
        pr = step.pr
        tail = (f"; retarget base {pr.base} -> {step.retarget_base}"
                if step.retarget_base else "")
        lines.append(f"  STOP before    #{pr.number:<5} {pr.title[:48]} "
                     f"(excluded{tail})")
    if not plan_.steps and not plan_.excluded:
        lines.append("  !! nothing to land")
    return lines
