from collections.abc import Iterator
from typing import Any

from django.test import SimpleTestCase
from django.urls import URLPattern, URLResolver, get_resolver
from rest_framework.generics import GenericAPIView
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory, force_authenticate
from rest_framework.views import APIView

from airone.lib.access import Access, AccessPolicyMixin, DataRef, uses_access_policy
from airone.lib.acl import ACLType
from airone.lib.test import AironeTestCase
from user.models import User


def _routed_actions() -> Iterator[tuple[type[APIView], str]]:
    """Every (view class, action) reachable through an api_v2 URL."""

    def walk(patterns: list[Any]) -> Iterator[tuple[type[APIView], str]]:
        for pattern in patterns:
            if isinstance(pattern, URLResolver):
                yield from walk(pattern.url_patterns)
                continue
            assert isinstance(pattern, URLPattern)
            view_class = getattr(pattern.callback, "cls", None)
            if not view_class or ".api_v2." not in view_class.__module__:
                continue
            actions = getattr(pattern.callback, "actions", None)
            if actions:
                names = set(actions.values())
            else:
                names = {m for m in view_class.http_method_names if hasattr(view_class, m)}
                names.discard("options")
            for name in names:
                yield view_class, name

    yield from walk(get_resolver().url_patterns)


def _name(view_class: type[APIView]) -> str:
    return "%s.%s" % (view_class.__module__, view_class.__name__)


class AccessPolicyInventoryTest(SimpleTestCase):
    """Every api_v2 route declares what it requires, or is listed as not migrated yet."""

    # Views that still authorize by hand. Shrink only: migrate a view to
    # AccessPolicyMixin and delete its line. Never add a new view here.
    NOT_MIGRATED = {
        "acl.api_v2.views.ACLAPI",
        "acl.api_v2.views.ACLHistoryAPI",
        "common.api_v2.views.CommonImportAPI",
        "common.api_v2.views.CommonImportPreviewAPI",
        "entity.api_v2.views.EntityAPI",
        "entity.api_v2.views.EntityAttrNameAPI",
        "entity.api_v2.views.EntityDiffAPI",
        "entity.api_v2.views.EntityEntryAPI",
        "entity.api_v2.views.EntityExportAPI",
        "entity.api_v2.views.EntityHistoryAPI",
        "entity.api_v2.views.EntityImportAPI",
        "entity.api_v2.views.EntityImportPreviewAPI",
        "entry.api_v2.views.AdvancedSearchAPI",
        "entry.api_v2.views.AdvancedSearchChainAPI",
        "entry.api_v2.views.AdvancedSearchResultAPI",
        "entry.api_v2.views.EntryAPI",
        "entry.api_v2.views.EntryAliasAPI",
        "entry.api_v2.views.EntryAttrReferralsAPI",
        "entry.api_v2.views.EntryAttributeValueRestoreAPI",
        "entry.api_v2.views.EntryBulkDeleteAPI",
        "entry.api_v2.views.EntryBulkUpdateAPI",
        "entry.api_v2.views.EntryBulkUpdateRollbackAPI",
        "entry.api_v2.views.EntryBulkUpdateRollbackCheckAPI",
        "entry.api_v2.views.EntryExportAPI",
        "entry.api_v2.views.EntryImportAPI",
        "entry.api_v2.views.EntryImportPreviewAPI",
        "entry.api_v2.views.EntryNetworkSearchAPI",
        "entry.api_v2.views.ItemRollbackAPI",
        "entry.api_v2.views.searchAPI",
        "group.api_v2.views.GroupAPI",
        "group.api_v2.views.GroupExportAPI",
        "group.api_v2.views.GroupImportAPI",
        "group.api_v2.views.GroupTreeAPI",
        "job.api_v2.views.JobAPI",
        "job.api_v2.views.JobListAPI",
        "role.api_v2.views.RoleAPI",
        "role.api_v2.views.RoleExportAPI",
        "role.api_v2.views.RoleImportAPI",
        "user.api_v2.views.PasswordResetAPI",
        "user.api_v2.views.PasswordResetConfirmAPI",
        "user.api_v2.views.UserAPI",
        "user.api_v2.views.UserActivityAPI",
        "user.api_v2.views.UserAuthAPI",
        "user.api_v2.views.UserExportAPI",
        "user.api_v2.views.UserImportAPI",
        "user.api_v2.views.UserMeAPI",
        "user.api_v2.views.UserPasswordAPI",
        "user.api_v2.views.UserPasswordBySuperuserAPI",
        "user.api_v2.views.UserTokenAPI",
    }

    def test_every_routed_action_is_declared(self) -> None:
        undeclared: set[str] = set()
        unmigrated: set[str] = set()
        for view_class, action in _routed_actions():
            if not uses_access_policy(view_class):
                unmigrated.add(_name(view_class))
            elif action not in view_class.access_policy:  # type: ignore[attr-defined]
                undeclared.add("%s:%s" % (_name(view_class), action))

        self.assertEqual(undeclared, set(), "Routed actions without an access rule")
        self.assertEqual(
            unmigrated,
            self.NOT_MIGRATED,
            "New api_v2 views must use AccessPolicyMixin; migrated ones must leave NOT_MIGRATED",
        )


def _nothing(data: Any, view: Any) -> list[Any]:
    return []


class _View(AccessPolicyMixin, APIView):
    access_policy = {
        "get": Access.collection(reason="open to any signed-in user"),
        "delete": Access.superuser(),
    }

    def get(self, request: Request) -> Response:
        return Response()

    def post(self, request: Request) -> Response:
        return Response()

    def put(self, request: Request) -> Response:
        return Response()

    def delete(self, request: Request) -> Response:
        return Response()


class _UnguardedView(_View):
    # Dropping the configured permissions must not drop the policy.
    permission_classes = []
    access_policy = {**_View.access_policy, "put": Access.collection(reason="test")}


class _NoValidationView(AccessPolicyMixin, GenericAPIView[Any]):
    # Declares a body reference, then saves without validating through
    # get_serializer(), so the reference is never checked.
    access_policy = {
        "post": Access.collection(reason="test", data_refs=[DataRef(ACLType.Writable, _nothing)])
    }

    def post(self, request: Request) -> Response:
        return Response()


class AccessPolicyTest(AironeTestCase):
    def test_unchecked_body_reference_fails_loudly(self) -> None:
        with self.assertRaises(RuntimeError):
            self._call(_NoValidationView, "post")

    def test_head_follows_get(self) -> None:
        self.assertEqual(self._call(_View, "head"), 200)

    def _call(self, view_class: type[APIView], method: str, **user_attrs: Any) -> int:
        user = User.objects.create(username="user-%d" % User.objects.count(), **user_attrs)
        request = getattr(APIRequestFactory(), method)("/")
        force_authenticate(request, user=user)
        return int(view_class.as_view()(request).status_code)

    def test_declared_action_is_allowed(self) -> None:
        self.assertEqual(self._call(_View, "get"), 200)

    def test_undeclared_action_is_refused(self) -> None:
        self.assertEqual(self._call(_View, "post"), 403)
        self.assertEqual(self._call(_View, "post", is_superuser=True), 403)

    def test_superuser_rule(self) -> None:
        self.assertEqual(self._call(_View, "delete"), 403)
        self.assertEqual(self._call(_View, "delete", is_superuser=True), 200)

    def test_readonly_user_is_limited_to_safe_methods(self) -> None:
        self.assertEqual(self._call(_UnguardedView, "put"), 200)
        self.assertEqual(self._call(_UnguardedView, "put", is_readonly=True), 403)
        self.assertEqual(self._call(_UnguardedView, "get", is_readonly=True), 200)

    def test_policy_survives_overridden_permission_classes(self) -> None:
        self.assertEqual(self._call(_UnguardedView, "post"), 403)

    def test_anonymous_is_refused(self) -> None:
        response = _UnguardedView.as_view()(APIRequestFactory().get("/"))
        self.assertEqual(response.status_code, 403)
