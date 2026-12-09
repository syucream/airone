"""Reference model of the ACL decision (user/models.py: User.has_permission).

This is the specification, written as a function small enough to review in one
sitting. The implementation is compared against it over every configuration of
a small world (acl/tests/test_formal_model.py), the approach AWS uses for Cedar
(differential testing against a reference model).

Levels are the ACLType values: Nothing=1, Readable=2, Writable=4, Full=8.
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import product
from typing import Iterator

NOTHING, READABLE, WRITABLE, FULL = 1, 2, 4, 8
LEVELS = (NOTHING, READABLE, WRITABLE, FULL)
NO_GRANT = 0


@dataclass(frozen=True)
class Obj:
    is_public: bool
    default_permission: int
    # Highest level granted to each role the user belongs to (NO_GRANT if none).
    grants: tuple[int, ...] = ()

    def allows(self, level: int) -> bool:
        return (
            self.is_public
            or level <= self.default_permission
            or level <= max(self.grants, default=NO_GRANT)
        )


def permitted(
    level: int,
    chain: tuple[Obj, ...],
    *,
    is_superuser: bool = False,
    is_readonly: bool = False,
) -> bool:
    """``chain`` is the object and everything above it, e.g. (entity, entry).

    Access needs the level on every object of the chain: a restricted Entity
    restricts its Entries no matter how open they are.
    """
    if is_superuser:
        return True
    if is_readonly and level > READABLE:
        return False
    return all(obj.allows(level) for obj in chain)


def objects(roles: int = 1) -> Iterator[Obj]:
    """Every object configuration for a user who belongs to ``roles`` roles."""
    grant_levels = (NO_GRANT, READABLE, WRITABLE, FULL)
    for is_public, default in product((True, False), LEVELS):
        for grants in product(grant_levels, repeat=roles):
            yield Obj(is_public, default, grants)


# ---- properties of the specification itself --------------------------------
# These are what the team should agree the ACL means. They are checked over
# the whole small world by tools/tests/test_formal_models.py.


def check_properties() -> list[str]:
    failures: list[str] = []
    for entity, entry in product(objects(), repeat=2):
        for readonly in (False, True):
            answers = {
                level: permitted(level, (entity, entry), is_readonly=readonly) for level in LEVELS
            }
            # A higher level implies every lower level.
            for low, high in zip(LEVELS, LEVELS[1:]):
                if answers[high] and not answers[low]:
                    failures.append(f"not monotonic: {entity} {entry} readonly={readonly}")
            for level in LEVELS:
                # An Entry is never more accessible than its Entity.
                if answers[level] and not permitted(level, (entity,), is_readonly=readonly):
                    failures.append(f"entry exceeds entity: {entity} {entry} level={level}")
                # Read-only users never write.
                if readonly and level > READABLE and answers[level]:
                    failures.append(f"readonly user writes: {entity} {entry} level={level}")
                # Superusers are never denied.
                if not permitted(level, (entity, entry), is_superuser=True, is_readonly=readonly):
                    failures.append(f"superuser denied: {entity} {entry} level={level}")
    return failures
