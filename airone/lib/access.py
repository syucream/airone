"""Declarative, deny-by-default authorization for DRF views.

A view lists, per action, what a caller needs. Everything is decided before the
handler runs, so a handler cannot forget a check, and an action that is not
listed is refused.

    class TriggerAPI(AccessPolicyMixin, viewsets.ModelViewSet):
        access_policy = {
            "list": Access.listing(scope=acl_scope("entity")),
            "retrieve": Access.object(ACLType.Readable, via=lambda t: t.entity),
            "create": Access.collection(
                refs=[body_ref(Entity, ACLType.Writable, "entity_id")],
                reason="governed by the model named in the body",
            ),
        }

Plain ``APIView`` handlers have no action name; they are keyed by the lower-case
HTTP method ("get", "post", ...).
"""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from functools import wraps
from typing import TYPE_CHECKING, Any, ClassVar, cast

from django.db.models import Model, QuerySet
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import SAFE_METHODS, BasePermission
from rest_framework.request import Request
from rest_framework.views import APIView

from airone.lib.acl import ACLReader, ACLType
from airone.lib.log import Logger

if TYPE_CHECKING:
    from acl.models import ACLBase
    from user.models import User

RefResolver = Callable[[Request, Any], Iterable["ACLBase"]]
Scope = Callable[["User", QuerySet[Any]], QuerySet[Any]]

_DECIDED = "_access_policy_decided"


@dataclass(frozen=True)
class Ref:
    """Objects, other than the one in the URL, that the request touches."""

    level: ACLType
    resolve: RefResolver


@dataclass(frozen=True)
class Access:
    """What one action requires. Build it with the classmethods below."""

    level: ACLType | None = None
    on_object: bool = False
    via: Callable[[Any], "ACLBase"] | None = None
    refs: tuple[Ref, ...] = ()
    scope: Scope | None = None
    superuser_only: bool = False
    allow_readonly: bool | None = None
    reason: str = ""

    @classmethod
    def object(
        cls,
        level: ACLType,
        *,
        via: Callable[[Any], "ACLBase"] | None = None,
        refs: Iterable[Ref] = (),
        scope: Scope | None = None,
        allow_readonly: bool | None = None,
    ) -> "Access":
        """Require ``level`` on the object the URL points at (``view.get_object()``).

        ``via`` maps it to the object that carries its ACL, for models that have
        none of their own. ``scope`` hides objects from the lookup, turning a
        refusal into a 404.
        """
        return cls(
            level=level,
            on_object=True,
            via=via,
            refs=tuple(refs),
            scope=scope,
            allow_readonly=allow_readonly,
        )

    @classmethod
    def listing(
        cls, *, scope: Scope, refs: Iterable[Ref] = (), allow_readonly: bool | None = None
    ) -> "Access":
        """A collection read whose rows are narrowed to what the caller may see."""
        return cls(scope=scope, refs=tuple(refs), allow_readonly=allow_readonly)

    @classmethod
    def collection(
        cls,
        *,
        reason: str,
        refs: Iterable[Ref] = (),
        allow_readonly: bool | None = None,
    ) -> "Access":
        """An action with no URL object. ``reason`` says why ``refs`` are enough."""
        return cls(refs=tuple(refs), allow_readonly=allow_readonly, reason=reason)

    @classmethod
    def superuser(cls) -> "Access":
        return cls(superuser_only=True)

    def readonly_user_allowed(self, request: Request) -> bool:
        if self.allow_readonly is not None:
            return self.allow_readonly
        return request.method in SAFE_METHODS


def _as_id(value: Any) -> int:
    # A serializer may coerce what we would skip (" 12", 12.0), so anything that
    # is not plainly an id is refused instead of being left unchecked.
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return int(value)
    raise ValidationError("Invalid object reference was specified")


def body_ref(model: type[Model], level: ACLType, key: str, item_key: str | None = None) -> Ref:
    """Require ``level`` on the ``model`` rows whose ids are in ``request.data[key]``.

    The value is one id or a list of them; with ``item_key`` it is a list of
    objects holding the id there. Ids that match nothing grant nothing: rejecting
    them stays the serializer's job.
    """

    def resolve(request: Request, view: Any) -> Iterable["ACLBase"]:
        data = request.data
        if not isinstance(data, Mapping):
            raise ValidationError("Request body must be an object")
        if key not in data or data[key] is None:
            return []

        raw = data[key]
        values = raw if isinstance(raw, list) else [raw]
        if item_key is not None:
            if not all(isinstance(x, Mapping) and item_key in x for x in values):
                raise ValidationError("Invalid object reference was specified")
            values = [x[item_key] for x in values]
        return cast(
            "Iterable[ACLBase]",
            model._default_manager.filter(id__in={_as_id(x) for x in values}),
        )

    return Ref(level, resolve)


def url_ref(model: type[Model], level: ACLType, kwarg: str = "pk") -> Ref:
    """Require ``level`` on the ``model`` row a URL argument names.

    For routes whose URL object is not what ``view.get_object()`` returns, such
    as a list nested under a parent.
    """

    def resolve(request: Request, view: Any) -> Iterable["ACLBase"]:
        return cast(
            "Iterable[ACLBase]", model._default_manager.filter(id=_as_id(view.kwargs[kwarg]))
        )

    return Ref(level, resolve)


def acl_scope(path: str | None = None, level: ACLType = ACLType.Readable) -> Scope:
    """Narrow a queryset to rows the user holds ``level`` on.

    ``path`` names the foreign key to the object that carries the ACL; without it
    the rows carry their own. Permissions are evaluated in Python, once per
    distinct ACL object.
    """

    def apply(user: "User", queryset: QuerySet[Any]) -> QuerySet[Any]:
        if user.is_superuser:
            return queryset

        reader = ACLReader(user)
        if path is None:
            holders: Iterable[Any] = queryset
        else:
            related = queryset.model._meta.get_field(path).related_model
            holders = cast("type[Model]", related)._default_manager.filter(
                id__in=queryset.values(path)
            )
        permitted = [x.id for x in holders if reader.has_permission(x, level)]
        return queryset.filter(**{"%s__in" % (path or "id"): permitted})

    return apply


class AccessPolicy(BasePermission):
    """Enforces ``view.access_policy``. Installed by ``AccessPolicyMixin``."""

    def has_permission(self, request: Request, view: Any) -> bool:
        setattr(request, _DECIDED, True)

        rule: Access | None = view.get_access_rule()
        if rule is None:
            Logger.warning(
                "%s has no access rule for %s" % (type(view).__name__, view.get_access_action())
            )
            return False

        user = request.user
        if not user.is_authenticated:
            return False
        if user.is_readonly and not rule.readonly_user_allowed(request):
            return False
        if rule.superuser_only:
            return bool(user.is_superuser)

        if rule.on_object:
            # Looked up here, not left to the handler, so a handler that never
            # calls get_object() is still covered. Runs has_object_permission.
            view.get_object()

        for ref in rule.refs:
            for obj in ref.resolve(request, view):
                if not user.has_permission(obj, ref.level):
                    return False
        return True

    def has_object_permission(self, request: Request, view: Any, obj: Any) -> bool:
        rule: Access | None = view.get_access_rule()
        if rule is None or not rule.on_object or rule.level is None:
            return False

        user = request.user
        target = rule.via(obj) if rule.via else obj
        return bool(
            user.is_authenticated and target is not None and user.has_permission(target, rule.level)
        )


class AccessPolicyMixin:
    """Put first in a view's bases. ``access_policy`` maps action -> ``Access``."""

    access_policy: ClassVar[Mapping[str, Access]] = {}

    def get_access_action(self) -> str:
        view = cast(Any, self)
        action = getattr(view, "action", None)
        return str(action or view.request.method.lower())

    def get_access_rule(self) -> Access | None:
        return self.access_policy.get(self.get_access_action())

    def get_permissions(self) -> list[BasePermission]:
        # Appended here so that overriding permission_classes cannot drop it.
        return [*super().get_permissions(), AccessPolicy()]  # type: ignore[misc]

    def initial(self, request: Request, *args: Any, **kwargs: Any) -> None:
        super().initial(request, *args, **kwargs)  # type: ignore[misc]
        if not getattr(request, _DECIDED, False):
            raise PermissionDenied()

    def __init_subclass__(cls, **kwargs: Any) -> None:
        # A view that defines get_queryset()/get_object() itself sits ahead of
        # this mixin in the MRO, so overriding them here would be bypassed.
        # Wrap whatever the finished class resolves to instead.
        super().__init_subclass__(**kwargs)
        for name, wrap in (("get_queryset", _scoped), ("get_object", _memoized)):
            method = getattr(cls, name, None)
            if method is not None and not getattr(method, "_access_policy_wrapped", False):
                setattr(cls, name, wrap(method))


def _scoped(get_queryset: Callable[[Any], QuerySet[Any]]) -> Callable[[Any], QuerySet[Any]]:
    @wraps(get_queryset)
    def wrapper(self: Any) -> QuerySet[Any]:
        # Only the outermost call narrows, so super() chains do not repeat it.
        if getattr(self, "_access_policy_scoping", False):
            return get_queryset(self)
        self._access_policy_scoping = True
        try:
            queryset = get_queryset(self)
        finally:
            self._access_policy_scoping = False

        rule: Access | None = self.get_access_rule()
        if rule is None or rule.scope is None or getattr(self, "swagger_fake_view", False):
            return queryset
        return rule.scope(self.request.user, queryset)

    wrapper._access_policy_wrapped = True  # type: ignore[attr-defined]
    return wrapper


def _memoized(get_object: Callable[[Any], Any]) -> Callable[[Any], Any]:
    @wraps(get_object)
    def wrapper(self: Any) -> Any:
        # The policy already fetched and authorized it; hand the same row back.
        if not hasattr(self, "_access_policy_object"):
            self._access_policy_object = get_object(self)
        return self._access_policy_object

    wrapper._access_policy_wrapped = True  # type: ignore[attr-defined]
    return wrapper


def uses_access_policy(view_class: type[APIView]) -> bool:
    return issubclass(view_class, AccessPolicyMixin)
