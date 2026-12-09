"""A tiny explicit-state model checker.

It does what TLC does for a TLA+ specification of a finite system, at a scale
that fits in memory: breadth-first exploration of every reachable state of a
nondeterministic transition system, then checks over the resulting graph.

Three kinds of property are supported:

* ``invariant(state)``             must hold in every reachable state
* ``step(before, action, after)``  must hold for every transition
* ``goal(state)``                  must stay reachable from every reachable
                                   state (CTL ``AG EF goal``); a violation is a
                                   state the system can get stuck in

Because exploration is breadth-first, a reported counterexample is a shortest
trace from the initial state.

States must be hashable values. ``next_states(state)`` yields
``(action_label, next_state)`` pairs.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Generic, Hashable, Iterable, Mapping, TypeVar

S = TypeVar("S", bound=Hashable)


@dataclass
class Violation(Generic[S]):
    property_name: str
    kind: str  # "invariant" | "step" | "goal"
    # [(action that led here, state)]; the first action is "<init>"
    trace: list[tuple[str, S]]

    def format(self, show: Callable[[S], str] = repr) -> str:
        lines = [f"{self.kind} violated: {self.property_name}"]
        for index, (action, state) in enumerate(self.trace):
            lines.append(f"  {index:2d}. {action:<34} {show(state)}")
        return "\n".join(lines)


@dataclass
class Result(Generic[S]):
    states: int
    transitions: int
    violations: list[Violation[S]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.violations

    def violated(self) -> set[str]:
        return {v.property_name for v in self.violations}

    def get(self, property_name: str) -> Violation[S] | None:
        for violation in self.violations:
            if violation.property_name == property_name:
                return violation
        return None


def check(
    init: S,
    next_states: Callable[[S], Iterable[tuple[str, S]]],
    *,
    invariants: Mapping[str, Callable[[S], bool]] | None = None,
    steps: Mapping[str, Callable[[S, str, S], bool]] | None = None,
    goals: Mapping[str, Callable[[S], bool]] | None = None,
    max_states: int = 2_000_000,
) -> Result[S]:
    """Explore everything reachable from ``init`` and check the properties.

    Only the first (shortest) counterexample is kept per property.
    """
    invariants = invariants or {}
    steps = steps or {}
    goals = goals or {}

    parent: dict[S, tuple[S, str] | None] = {init: None}
    successors: dict[S, list[S]] = {}
    queue: deque[S] = deque([init])
    violations: dict[str, Violation[S]] = {}
    transitions = 0

    def trace_to(state: S) -> list[tuple[str, S]]:
        path: list[tuple[str, S]] = []
        cursor: S | None = state
        while cursor is not None:
            link = parent[cursor]
            if link is None:
                path.append(("<init>", cursor))
                cursor = None
            else:
                path.append((link[1], cursor))
                cursor = link[0]
        path.reverse()
        return path

    while queue:
        state = queue.popleft()
        for name, invariant in invariants.items():
            if name not in violations and not invariant(state):
                violations[name] = Violation(name, "invariant", trace_to(state))

        nexts: list[S] = []
        for action, after in next_states(state):
            transitions += 1
            nexts.append(after)
            for name, step in steps.items():
                if name not in violations and not step(state, action, after):
                    violations[name] = Violation(name, "step", trace_to(state) + [(action, after)])
            if after not in parent:
                if len(parent) >= max_states:
                    raise RuntimeError(f"state space exceeds {max_states} states")
                parent[after] = (state, action)
                queue.append(after)
        successors[state] = nexts

    if goals:
        predecessors: dict[S, list[S]] = {state: [] for state in parent}
        for state, nexts in successors.items():
            for after in nexts:
                predecessors[after].append(state)
        for name, goal in goals.items():
            can_reach = {state for state in parent if goal(state)}
            frontier = deque(can_reach)
            while frontier:
                state = frontier.popleft()
                for before in predecessors[state]:
                    if before not in can_reach:
                        can_reach.add(before)
                        frontier.append(before)
            # parent preserves BFS discovery order, so this is a shortest one
            stuck = next((state for state in parent if state not in can_reach), None)
            if stuck is not None:
                violations[name] = Violation(name, "goal", trace_to(stuck))

    return Result(len(parent), transitions, list(violations.values()))
