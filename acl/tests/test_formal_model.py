"""Differential test: User.has_permission against tools/formal/acl_model.py.

Every configuration of a small world is built in the database and the real
decision is compared with the reference model, through both code paths of
has_permission (per-role queries, and the ACLReader snapshot used by list
views). Bounded-exhaustive rather than sampled: bugs in rule combinations tend
to show up in small configurations, and a full sweep leaves no seed to chase.
"""

from itertools import product

from acl.models import ACLBase
from airone.lib.acl import ACLReader, ACLType
from airone.lib.test import AironeTestCase
from entity.models import Entity
from entry.models import Entry
from role.models import Role
from tools.formal import acl_model
from tools.formal.acl_model import NO_GRANT, Obj
from user.models import User


class ACLDifferentialTest(AironeTestCase):
    def setUp(self):
        super().setUp()
        owner = User.objects.create(username="owner")
        self.user = User.objects.create(username="member")
        self.roles = [Role.objects.create(name=f"role{i}") for i in range(2)]
        for role in self.roles:
            role.users.add(self.user)
        self.entity = Entity.objects.create(name="entity", created_user=owner)
        self.entry = Entry.objects.create(name="entry", schema=self.entity, created_user=owner)
        self.permissions = {
            (obj.id, level.id): obj._get_permission(level.id)
            for obj in (self.entity, self.entry)
            for level in ACLType.availables()
        }

    def _apply(self, target: ACLBase, spec: Obj) -> None:
        ACLBase.objects.filter(id=target.id).update(
            is_public=spec.is_public, default_permission=spec.default_permission
        )
        for role, grant in zip(self.roles, spec.grants):
            for level in ACLType.availables():
                permission = self.permissions[(target.id, level.id)]
                if level.id == grant:
                    role.permissions.add(permission)
                else:
                    role.permissions.remove(permission)

    def _compare(self, chain: tuple[Obj, ...], target: ACLBase, readonly: bool = False) -> None:
        user = User.objects.get(id=self.user.id)
        target = type(target).objects.get(id=target.id)
        reader = ACLReader(user)
        for level in ACLType.all():
            expected = acl_model.permitted(level.id, chain, is_readonly=readonly)
            context = f"level={level.name} chain={chain} readonly={readonly}"
            self.assertEqual(user.has_permission(target, level), expected, context)
            self.assertEqual(reader.has_permission(target, level), expected, f"snapshot {context}")

    def test_entity_and_entry_match_the_model(self):
        """Entity x Entry, one role: 32 x 32 configurations x 4 levels x 2 paths."""
        for entity_spec in acl_model.objects(roles=1):
            self._apply(self.entity, entity_spec)
            self._compare((entity_spec,), self.entity)
            for entry_spec in acl_model.objects(roles=1):
                self._apply(self.entry, entry_spec)
                self._compare((entity_spec, entry_spec), self.entry)

    def test_two_roles_and_readonly_match_the_model(self):
        """One object, two roles, read-only flag: the strongest grant wins."""
        grants = (NO_GRANT, ACLType.Readable.id, ACLType.Writable.id, ACLType.Full.id)
        for readonly in (False, True):
            User.objects.filter(id=self.user.id).update(is_readonly=readonly)
            for is_public, default, first, second in product(
                (True, False), (level.id for level in ACLType.all()), grants, grants
            ):
                spec = Obj(is_public, default, (first, second))
                self._apply(self.entity, spec)
                self._compare((spec,), self.entity, readonly)
