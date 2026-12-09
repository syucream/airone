"""Declarative, deny-by-default authorization for DRF views.

A view lists, per action, what a caller needs. Everything is decided before the
handler runs, so a handler cannot forget a check, and an action that is not
listed is refused.

    class TriggerAPI(AccessPolicyMixin, viewsets.ModelViewSet):
        access_policy = {
            "list": Access.listing(scope=acl_scope("entity")),
            "retrieve": Access.object(ACLType.Readable, via=lambda t: t.entity),
            "create": Access.collection(
                data_refs=[data_ref(Entity, ACLType.Writable, "entity_id")],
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
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import SAFE_METHODS, BasePermission
from rest_framework.request import Request
from rest_framework.views import APIView

from airone.lib.acl import ACLReader, ACLType
from airone.lib.log import Logger

if TYPE_CHECKING:
    from acl.models import ACLBase
    from user.models import User

RefResolver = Callable[[Request, Any], Iterable["ACLBase"]]
DataRefResolver = Callable[[Any, Any], Iterable["ACLBase"]]
Scope = Callable[["User", QuerySet[Any]], QuerySet[Any]]

_DECIDED = "_access_policy_decided"
_DATA_CHECKED = "_access_policy_data_checked"


@dataclass(frozen=True)
class Ref:
    """Objects the URL names, other than the one ``view.get_object()`` returns."""

    level: ACLType
    resolve: RefResolver


@dataclass(frozen=True)
class DataRef:
    """Objects the request body names.

    Resolved from the serializer's validated data, never from the raw body: the
    two can disagree (a form-encoded nested list has no top-level key), and what
    gets saved is the validated data.
    """

    level: ACLType
    resolve: DataRefResolver


@dataclass(frozen=True)
class Access:
    """What one action requires. Build it with the classmethods below."""

    level: ACLType | None = None
    on_object: bool = False
    via: Callable[[Any], "ACLBase"] | None = None
    refs: tuple[Ref, ...] = ()
    data_refs: tuple[DataRef, ...] = ()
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
        data_refs: Iterable[DataRef] = (),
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
            data_refs=tuple(data_refs),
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
        data_refs: Iterable[DataRef] = (),
        allow_readonly: bool | None = None,
    ) -> "Access":
        """An action with no URL object. ``reason`` says why the refs are enough."""
        return cls(
            refs=tuple(refs),
            data_refs=tuple(data_refs),
            allow_readonly=allow_readonly,
            reason=reason,
        )

    @classmethod
    def superuser(cls) -> "Access":
        return cls(superuser_only=True)

    def readonly_user_allowed(self, request: Request) -> bool:
        if self.allow_readonly is not None:
            return self.allow_readonly
        return request.method in SAFE_METHODS


def data_ref(model: type[Model], level: ACLType, key: str, item_key: str | None = None) -> DataRef:
    """Require ``level`` on the ``model`` rows whose ids are in ``validated_data[key]``.

    The value is one id or a list of them; with ``item_key`` it is a list of
    mappings holding the id there. A body without ``key`` is refused. Ids that
    match nothing grant nothing: rejecting them stays the serializer's job.
    """

    def resolve(data: Any, view: Any) -> Iterable["ACLBase"]:
        # Nothing to resolve means nothing was authorized, so refuse instead of
        # passing: a missing key or a list body must not skip the check.
        raw = data.get(key) if isinstance(data, Mapping) else None
        if raw is None:
            raise PermissionDenied()
        values = raw if isinstance(raw, list) else [raw]
        if item_key is not None:
            values = [x[item_key] for x in values]
        return cast("Iterable[ACLBase]", model._default_manager.filter(id__in=set(values)))

    return DataRef(level, resolve)


def url_ref(model: type[Model], level: ACLType, kwarg: str = "pk") -> Ref:
    """Require ``level`` on the ``model`` row a URL argument names.

    For routes whose URL object is not what ``view.get_object()`` returns, such
    as a list nested under a parent.
    """

    def resolve(request: Request, view: Any) -> Iterable["ACLBase"]:
        return cast("Iterable[ACLBase]", model._default_manager.filter(pk=view.kwargs[kwarg]))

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

        if rule.on_object and not getattr(view, "swagger_fake_view", False):
            # Looked up here, not left to the handler, so a handler that never
            # calls get_object() is still covered. Checked here too, because a
            # custom get_object() may skip check_object_permissions().
            if not self.has_object_permission(request, view, view.get_object()):
                return False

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
        if action:
            return str(action)
        # DRF serves HEAD with the GET handler.
        method = str(view.request.method).lower()
        return "get" if method == "head" else method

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
        wrappers = (
            ("get_queryset", _scoped),
            ("get_object", _memoized),
            ("get_serializer", _data_checked),
            ("finalize_response", _tripwired),
        )
        for name, wrap in wrappers:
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


def _data_checked(get_serializer: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(get_serializer)
    def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
        serializer = get_serializer(self, *args, **kwargs)
        rule: Access | None = self.get_access_rule()
        if rule is None or not rule.data_refs or "data" not in kwargs:
            return serializer

        run_validation = serializer.run_validation

        def checked(*v_args: Any, **v_kwargs: Any) -> Any:
            validated = run_validation(*v_args, **v_kwargs)
            user = self.request.user
            for ref in rule.data_refs:
                for obj in ref.resolve(validated, self):
                    if not user.has_permission(obj, ref.level):
                        raise PermissionDenied()
            setattr(self.request, _DATA_CHECKED, True)
            return validated

        serializer.run_validation = checked
        return serializer

    wrapper._access_policy_wrapped = True  # type: ignore[attr-defined]
    return wrapper


def _tripwired(finalize_response: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(finalize_response)
    def wrapper(self: Any, request: Any, response: Any, *args: Any, **kwargs: Any) -> Any:
        # A handler that succeeded without validating through get_serializer()
        # never had its body references checked. Too late to undo, so be loud.
        rule: Access | None = self.get_access_rule()
        if (
            rule is not None
            and rule.data_refs
            and response.status_code < 400
            and not getattr(request, _DATA_CHECKED, False)
        ):
            raise RuntimeError(
                "%s.%s declares data_refs but never validated its body"
                % (type(self).__name__, self.get_access_action())
            )
        return finalize_response(self, request, response, *args, **kwargs)

    wrapper._access_policy_wrapped = True  # type: ignore[attr-defined]
    return wrapper


def uses_access_policy(view_class: type[APIView]) -> bool:
    return issubclass(view_class, AccessPolicyMixin)
