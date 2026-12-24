"""Property-based tests for the ACL module.

Example-based tests in this package check one hand-built ACL configuration
each. These tests let Hypothesis generate the configuration instead (which
roles exist, who belongs to them directly or through nested groups, which
permission each role holds on the model, attribute schema, item and
attribute, and their is_public / default_permission), and check laws that
must hold for every configuration:

- User.has_permission matches a reference model computed from the
  configuration alone (parents first, then is_public, default_permission and
  the active roles the user reaches), and superusers can do anything;
- the request-scoped ACLReader snapshot agrees with User.has_permission, and
  get_permission_level / get_permitted_objects agree with it too;
- through the ACL API (/acl/api/v2/acls/<id>), each change gets the status
  the current rules call for, an accepted change is applied exactly as
  requested and leaves every other grant alone, a rejected change changes
  nothing, advanced search follows every change, and no accepted change
  leaves an object that nobody but a superuser can manage.

Run them with the dev extra installed (uv sync --extra dev), as CI does.
"""

import functools
import json
import os
from typing import Any, Callable

from django.db import transaction
from hypothesis import HealthCheck, currently_in_test_context, example, given, note, settings
from hypothesis import strategies as st

from acl.models import ACLBase
from airone.lib.acl import ACLReader, ACLType, get_permission_level, get_permitted_objects
from airone.lib.test import AironeViewTest
from airone.lib.types import AttrType
from entity.models import Entity, EntityAttr
from entry.models import Attribute, Entry
from group.models import Group
from role.models import Role
from user.models import User

# On CI the inputs are derived from each test instead of drawn at random, so a
# property that only fails on rare inputs cannot break an unrelated pull
# request; local runs keep exploring new inputs and saving failures.
_ON_CI = bool(os.environ.get("CI"))


def _settings(max_examples: int) -> settings:
    return settings(
        max_examples=max_examples,
        deadline=None,
        suppress_health_check=[HealthCheck.too_slow],
        derandomize=_ON_CI,
        **({"database": None} if _ON_CI else {}),
    )


class _Rollback(Exception):
    pass


def property_test(
    max_examples: int = 100, examples: list[dict[str, Any]] | None = None, **strategies: Any
) -> Callable[..., Any]:
    """Run a test method as a Hypothesis property, one DB transaction per example.

    examples are always run before the generated ones, like @example: use them
    for cases that matter but that generation does not reliably reach.

    hypothesis.extra.django.TestCase re-runs Django's per-test setup for every
    example, which would also re-run the settings and search index preparation
    of AironeTestCase.setUp. Each example here runs in an atomic block that is
    always rolled back instead, so the setUp fixtures stay and examples cannot
    see each other's rows. Search documents are not rolled back: a property
    that indexes must remove what it indexed.
    """

    def decorator(method: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(method)
        def wrapper(self: AironeViewTest) -> None:
            def run(**kwargs: Any) -> None:
                try:
                    with transaction.atomic():
                        method(self, **kwargs)
                        raise _Rollback()
                except _Rollback:
                    pass

            # Every property shares this inner function, so give Hypothesis the
            # test's own name: failure reports name the test, and each test
            # keeps its own entry in the example database. The digest attribute
            # is internal to Hypothesis (pinned in pyproject.toml); without it
            # all properties would share one database key.
            run.__name__ = method.__name__
            run.__qualname__ = method.__qualname__
            run._hypothesis_internal_add_digest = method.__qualname__.encode()  # type: ignore[attr-defined]
            test = given(**strategies)(run)
            for kwargs in examples or []:
                test = example(**kwargs)(test)
            _settings(max_examples)(test)()

        return wrapper

    return decorator


LEVELS = [ACLType.Nothing, ACLType.Readable, ACLType.Writable, ACLType.Full]
GRANTABLE = [ACLType.Readable, ACLType.Writable, ACLType.Full]
OBJECTS = ["entity", "entity_attr", "entry", "attr"]
# How a role reaches the user under test: not at all, directly, or through the
# group the user belongs to or that group's parent, as member or as admin.
MEMBERSHIPS = ["none", "user", "admin_user", "group", "parent_group", "admin_group"]
# The objects whose permission an object also requires.
PARENTS = {
    "entity": [],
    "entity_attr": ["entity"],
    "entry": ["entity"],
    "attr": ["entity_attr", "entity", "entry"],
}


def acls_of(names: list[str]) -> st.SearchStrategy[dict[str, dict[str, Any]]]:
    return st.fixed_dictionaries(
        {
            name: st.fixed_dictionaries(
                {"is_public": st.booleans(), "default": st.sampled_from([x.id for x in LEVELS])}
            )
            for name in names
        }
    )


object_acls = acls_of(OBJECTS)
# For the ACL API tests the model and the attribute schema stay public, so that
# the user can reach Full on the item and its attribute often enough for the
# API to accept changes, and only the ACL of those two decides the outcome.
item_acls = acls_of(["entry", "attr"])
# A role normally holds one level per object, but the data model allows
# several, so generate that too.
grant_sets = st.sampled_from(
    [
        [],
        [ACLType.Readable],
        [ACLType.Writable],
        [ACLType.Full],
        [ACLType.Readable, ACLType.Writable],
        [ACLType.Writable, ACLType.Full],
    ]
)
one_role = st.fixed_dictionaries(
    {
        "is_active": st.booleans(),
        "grants": st.fixed_dictionaries({name: grant_sets for name in OBJECTS}),
    }
)
role_configs = st.lists(
    st.fixed_dictionaries({"membership": st.sampled_from(MEMBERSHIPS)}).flatmap(
        lambda m: one_role.map(lambda r: m | r)
    ),
    max_size=3,
)

# One change through the ACL API: any subset of the fields the API accepts.
acl_changes = st.fixed_dictionaries(
    {"target": st.sampled_from(["entry", "attr"])},
    optional={
        "is_public": st.booleans(),
        "default_permission": st.sampled_from([x.id for x in LEVELS]),
        "acl_settings": st.lists(
            st.tuples(st.integers(0, 4), st.sampled_from([x.id for x in LEVELS])),
            max_size=3,
            unique_by=lambda x: x[0],
        ),
    },
)


class ACLPropertyTestBase(AironeViewTest):
    """Fixtures shared by the property tests below.

    The properties are split over two classes so that the parallel test runner,
    which distributes whole classes, can run them on different workers.
    """

    def setUp(self) -> None:
        super().setUp()
        self.admin = User.objects.create(username="pbt-admin", is_superuser=True)

    # ------------------------------------------------------------------
    # Fixtures built per example
    # ------------------------------------------------------------------

    def _build(
        self,
        acls: dict[str, dict[str, Any]] | None,
        roles: list[dict[str, Any]],
        is_readonly: bool = False,
        index: bool = False,
    ) -> tuple[User, dict[str, ACLBase], list[Role]]:
        """Create the user under test, the four objects and the roles.

        The item is put in the search index only when index is True, since
        indexing dominates the cost of an example.
        """
        user = User.objects.create(username="pbt-user", is_readonly=is_readonly)
        parent_group = Group.objects.create(name="pbt-parent")
        group = Group.objects.create(name="pbt-group", parent_group=parent_group)
        user.groups.add(group)

        entity = self.create_entity(
            self.admin, "pbt-entity", attrs=[{"name": "secret", "type": AttrType.STRING}]
        )
        if index:
            entry = self.add_entry(self.admin, "pbt-item", entity, values={"secret": "S3CRET"})
        else:
            entry = Entry.objects.create(name="pbt-item", schema=entity, created_user=self.admin)
            entry.complement_attrs(self.admin)
        objects: dict[str, ACLBase] = {
            "entity": entity,
            "entity_attr": entity.attrs.get(name="secret"),
            "entry": entry,
            "attr": entry.attrs.get(schema__name="secret"),
        }
        for name, acl in (acls or {}).items():
            objects[name].is_public = acl["is_public"]
            objects[name].default_permission = acl["default"]
            objects[name].save()

        created_roles = []
        for index, config in enumerate(roles):
            role = self._create_role("pbt-role-%d" % index, config, objects)
            self._join(role, config["membership"], user, group)
            created_roles.append(role)

        # Reload so that nothing cached on the instances leaks into the checks.
        user = User.objects.get(id=user.id)
        objects = {name: type(obj).objects.get(id=obj.id) for name, obj in objects.items()}
        return user, objects, created_roles

    def _create_role(self, name: str, config: dict[str, Any], objects: dict[str, ACLBase]) -> Role:
        role = Role.objects.create(name=name, is_active=config["is_active"])
        for obj_name, levels in config["grants"].items():
            for level in levels:
                role.permissions.add(getattr(objects[obj_name], level.name))
        return role

    def _join(self, role: Role, membership: str, user: User, group: Group) -> None:
        """Make the role reach the user the given way; group's parent is used for parent_group."""
        match membership:
            case "user":
                role.users.add(user)
            case "admin_user":
                role.admin_users.add(user)
            case "group":
                role.groups.add(group)
            case "parent_group":
                role.groups.add(group.parent_group)
            case "admin_group":
                role.admin_groups.add(group)

    def _users_by_membership(self, role: Role, is_readonly: bool) -> dict[str, User]:
        """Create one user per way of reaching the role, each with groups of its own.

        Checking every way in each example keeps rare paths, such as an inactive
        role reached through a parent group, from depending on what Hypothesis
        happens to generate.
        """
        users = {}
        for membership in MEMBERSHIPS:
            user = User.objects.create(username="pbt-via-%s" % membership, is_readonly=is_readonly)
            parent_group = Group.objects.create(name="pbt-via-%s-parent" % membership)
            group = Group.objects.create(name="pbt-via-%s" % membership, parent_group=parent_group)
            user.groups.add(group)
            self._join(role, membership, user, group)
            users[membership] = User.objects.get(id=user.id)
        return users

    def _levels(self, user: User, obj: ACLBase) -> list[bool]:
        return [user.has_permission(obj, level) for level in GRANTABLE]


class ACLPermissionPropertyTest(ACLPropertyTestBase):
    # ------------------------------------------------------------------
    # Laws of User.has_permission
    # ------------------------------------------------------------------

    def _expected(
        self,
        acls: dict[str, Any],
        roles: list[dict[str, Any]],
        is_readonly: bool,
        name: str,
        level: ACLType,
    ) -> bool:
        """What User.has_permission should answer, computed from the configuration alone."""
        if is_readonly and level > ACLType.Readable:
            return False
        if not all(
            self._expected(acls, roles, is_readonly, parent, level) for parent in PARENTS[name]
        ):
            return False
        if acls[name]["is_public"] or level <= acls[name]["default"]:
            return True
        return any(
            role["is_active"]
            and role["membership"] != "none"
            and any(level <= granted for granted in role["grants"][name])
            for role in roles
        )

    def _assert_matches_model(
        self,
        user: User,
        objects: dict[str, ACLBase],
        acls: dict[str, Any],
        roles: list[dict[str, Any]],
        is_readonly: bool,
        label: str,
    ) -> None:
        reader = ACLReader(user)
        for name, obj in objects.items():
            expected = [self._expected(acls, roles, is_readonly, name, lv) for lv in GRANTABLE]
            self.assertEqual(self._levels(user, obj), expected, "%s, %s" % (name, label))
            self.assertEqual(
                [reader.has_permission(obj, level) for level in GRANTABLE],
                expected,
                "snapshot: %s, %s" % (name, label),
            )

    @property_test(acls=object_acls, role=one_role, roles=role_configs, is_readonly=st.booleans())
    def test_has_permission_and_snapshot_match_reference_model(
        self,
        acls: dict[str, Any],
        role: dict[str, Any],
        roles: list[dict[str, Any]],
        is_readonly: bool,
    ) -> None:
        # Several roles that may compete for one user.
        user, objects, _ = self._build(acls, roles, is_readonly)
        self._assert_matches_model(user, objects, acls, roles, is_readonly, "competing roles")

        # One role, reached by a user in every possible way.
        users = self._users_by_membership(self._create_role("pbt-role", role, objects), is_readonly)
        for membership, member in users.items():
            single = [role | {"membership": membership}]
            self._assert_matches_model(member, objects, acls, single, is_readonly, membership)

        user.is_superuser = True
        for name, obj in objects.items():
            self.assertEqual(self._levels(user, obj), [True, True, True], name)

    @property_test(max_examples=50, acls=object_acls, roles=role_configs)
    def test_permission_level_helpers_agree_with_has_permission(
        self, acls: dict[str, Any], roles: list[dict[str, Any]]
    ) -> None:
        user, objects, _ = self._build(acls, roles)
        # A deleted item is readable by everyone but must never be listed.
        Entry.objects.create(
            name="pbt-deleted",
            schema=objects["entity"],
            created_user=self.admin,
            is_public=True,
            is_active=False,
        )
        for name, obj in objects.items():
            granted = [level for level in GRANTABLE if user.has_permission(obj, level)]
            expected = max(granted).value if granted else ACLType.Nothing.value
            self.assertEqual(get_permission_level(user, obj), expected, name)

        for model in [Entity, EntityAttr, Entry, Attribute]:
            for level in GRANTABLE:
                self.assertEqual(
                    {x.id for x in get_permitted_objects(user, model, level)},
                    {
                        x.id
                        for x in model.objects.filter(is_active=True)
                        if user.has_permission(x, level)
                    },
                )


class ACLAPIPropertyTest(ACLPropertyTestBase):
    # ------------------------------------------------------------------
    # Laws of the ACL API
    # ------------------------------------------------------------------

    def _put_acl(self, obj: ACLBase, change: dict[str, Any], roles: list[Role]) -> int:
        body = {k: v for k, v in change.items() if k in ("is_public", "default_permission")}
        if "acl_settings" in change:
            body["acl_settings"] = [
                {"member_id": roles[index].id, "value": value}
                for index, value in change["acl_settings"]
                if index < len(roles)
            ]
        resp = self.client.put("/acl/api/v2/acls/%s" % obj.id, json.dumps(body), "application/json")
        if currently_in_test_context():
            note("PUT %s %r -> %d" % (change["target"], body, resp.status_code))
        return resp.status_code

    def _acl_state(self, obj: ACLBase) -> tuple[bool, int, dict[int, set[int]]]:
        """is_public, default_permission and the levels each role holds on obj."""
        obj = ACLBase.objects.get(id=obj.id)
        grants: dict[int, set[int]] = {}
        for role in Role.objects.filter(
            permissions__codename__startswith="%d." % obj.id
        ).distinct():
            grants[role.id] = {
                x.get_aclid() for x in role.permissions.filter(codename__startswith="%d." % obj.id)
            }
        return obj.is_public, obj.default_permission, grants

    def _assert_search_agrees(self, user: User, objects: dict[str, ACLBase]) -> None:
        resp = self.client.post(
            "/entry/api/v2/advanced_search/",
            json.dumps({"entities": [objects["entity"].id], "attrinfo": [{"name": "secret"}]}),
            "application/json",
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        entry = Entry.objects.get(id=objects["entry"].id)
        attr = Attribute.objects.get(id=objects["attr"].id)
        can_read_entry = user.has_permission(entry, ACLType.Readable)
        can_read_attr = can_read_entry and user.has_permission(attr, ACLType.Readable)
        note("search=%r can_read_entry=%r can_read_attr=%r" % (body, can_read_entry, can_read_attr))

        # The item is always listed, flagged by whether the user may read it,
        # and its attribute carries the value only when the user may read it.
        [result] = body["values"]
        self.assertEqual(result["entry"]["id"], entry.id)
        self.assertEqual(result["is_readable"], can_read_entry)
        if can_read_entry:
            secret = result["attrs"]["secret"]
            self.assertEqual(secret["is_readable"], can_read_attr)
            self.assertEqual(secret["value"], {"as_string": "S3CRET"} if can_read_attr else None)
        if not can_read_attr:
            self.assertNotIn("S3CRET", json.dumps(body))

    @property_test(
        max_examples=50,
        roles=role_configs,
        changes=st.lists(acl_changes, min_size=1, max_size=4),
    )
    def test_advanced_search_follows_every_acl_change(
        self, roles: list[dict[str, Any]], changes: list[dict[str, Any]]
    ) -> None:
        user, objects, created_roles = self._build(None, roles, index=True)
        try:
            for change in changes:
                self.client.force_login(self.admin)
                status = self._put_acl(objects[change["target"]], change, created_roles)
                self.assertEqual(status, 200)
                self.client.force_login(user)
                self._assert_search_agrees(user, objects)
        finally:
            Entry.objects.get(id=objects["entry"].id).unregister_es()

    @staticmethod
    def _can_act_through(role: Role) -> bool:
        """Whether some user could act through the role at all."""
        return role.is_active and (
            role.users.exists()
            or role.admin_users.exists()
            or role.groups.exists()
            or role.admin_groups.exists()
        )

    @property_test(
        max_examples=100,
        examples=[
            # The owner gives up Full on a public item: accepted, and the role
            # then holds only the new level.
            {
                "acls": {
                    "entry": {"is_public": True, "default": ACLType.Nothing.id},
                    "attr": {"is_public": True, "default": ACLType.Nothing.id},
                },
                "roles": [],
                "is_owner": True,
                "changes": [{"target": "entry", "acl_settings": [(0, ACLType.Writable.id)]}],
            },
            # The owner gives up Full on a private item that nobody else holds
            # Full on: rejected.
            {
                "acls": {
                    "entry": {"is_public": False, "default": ACLType.Nothing.id},
                    "attr": {"is_public": False, "default": ACLType.Nothing.id},
                },
                "roles": [],
                "is_owner": True,
                "changes": [{"target": "entry", "acl_settings": [(0, ACLType.Writable.id)]}],
            },
        ],
        acls=item_acls,
        roles=role_configs,
        is_owner=st.booleans(),
        changes=st.lists(acl_changes, min_size=1, max_size=4),
    )
    def test_acl_api_applies_changes_without_orphaning_the_object(
        self,
        acls: dict[str, Any],
        roles: list[dict[str, Any]],
        is_owner: bool,
        changes: list[dict[str, Any]],
    ) -> None:
        # Two roles always exist besides the generated ones: one that holds Full
        # on the item and its attribute, which the user belongs to when they own
        # the item, and an active role of other people. Changes may give either
        # of them any level, so these cases come up often enough to be checked.
        full_on_item = {name: [] for name in OBJECTS} | {
            "entry": [ACLType.Full],
            "attr": [ACLType.Full],
        }
        no_grants: dict[str, list[ACLType]] = {name: [] for name in OBJECTS}
        roles = [
            {
                "membership": "user" if is_owner else "none",
                "is_active": True,
                "grants": full_on_item,
            },
            {"membership": "none", "is_active": True, "grants": no_grants},
        ] + roles
        user, objects, created_roles = self._build(acls, roles)
        self.client.force_login(user)
        for change in changes:
            obj = objects[change["target"]]
            is_public, default, grants = self._acl_state(obj)
            can_manage = user.has_permission(type(obj).objects.get(id=obj.id), ACLType.Full)
            status = self._put_acl(obj, change, created_roles)

            # What the change asks for, applied to the current ACL.
            listed = {
                created_roles[i].id: (roles[i], value)
                for i, value in change.get("acl_settings", [])
                if i < len(created_roles)
            }
            expected_grants = {k: v for k, v in grants.items() if k not in listed} | {
                k: {value} for k, (_, value) in listed.items() if value != ACLType.Nothing.id
            }
            expected = (
                change.get("is_public", is_public),
                change.get("default_permission", default),
                expected_grants,
            )

            # The current rules: only a user with Full may change the ACL. Such
            # a user may always leave the object open to everyone. Otherwise
            # every listed role must be active and include the user, and some
            # role must still hold Full afterwards. The last rule counts roles
            # nobody can act through, which the orphan check below exposes.
            open_to_all = expected[0] or expected[1] >= ACLType.Full.id
            if not can_manage:
                expected_status = 403
            elif open_to_all:
                expected_status = 200
            elif any(not r["is_active"] or r["membership"] == "none" for r, _ in listed.values()):
                expected_status = 403
            elif any(ACLType.Full.id in levels for levels in expected_grants.values()):
                expected_status = 200
            else:
                expected_status = 403
            self.assertEqual(status, expected_status)

            # An accepted change is applied exactly as requested and leaves every
            # other grant alone; a rejected change changes nothing.
            self.assertEqual(
                self._acl_state(obj),
                expected if status == 200 else (is_public, default, grants),
            )
            if status != 200:
                continue

            # An accepted change must leave somebody other than a superuser able
            # to manage the object: it is open to everyone, the user still has
            # Full, or an active role with members still holds Full on it.
            holders = Role.objects.filter(
                id__in=[k for k, v in expected_grants.items() if ACLType.Full.id in v]
            )
            if (
                open_to_all
                or user.has_permission(type(obj).objects.get(id=obj.id), ACLType.Full)
                or any(self._can_act_through(r) for r in holders)
            ):
                continue
            # KNOWN VIOLATION, pinned by test_known_violation_unusable_role_counts_as_admin:
            # the only roles left holding Full are inactive or have no members.
            # Remove this exemption once that test starts failing.
            self.assertTrue(holders.exists(), "nobody can manage the ACL any more")

    # ------------------------------------------------------------------
    # KNOWN VIOLATIONS
    #
    # These tests pin current behavior that breaks a property above, so that
    # the property can still run on every other input. When a fix lands, the
    # pinned test fails: delete it and the matching exemption in the property.
    # ------------------------------------------------------------------

    def test_known_violation_unusable_role_counts_as_admin(self) -> None:
        # User.is_permitted_to_change counts every role holding Full on the
        # object as an administrator that remains after the change, including
        # roles that are inactive and roles that have no members. A user who
        # can manage a public item can therefore make it private while only
        # such a role holds Full on it, and afterwards nobody but a superuser
        # can change its ACL.
        for is_active in [False, True]:
            with self.subTest(is_active=is_active), transaction.atomic():
                user, objects, _ = self._build(
                    {"entry": {"is_public": True, "default": ACLType.Nothing.id}},
                    [
                        {
                            "membership": "none",
                            "is_active": is_active,
                            "grants": {name: [] for name in OBJECTS} | {"entry": [ACLType.Full]},
                        }
                    ],
                )
                self.client.force_login(user)
                status = self._put_acl(
                    objects["entry"], {"target": "entry", "is_public": False}, []
                )

                self.assertEqual(status, 200)
                entry = Entry.objects.get(id=objects["entry"].id)
                self.assertFalse(entry.is_public)
                self.assertFalse(user.has_permission(entry, ACLType.Full))
                transaction.set_rollback(True)
