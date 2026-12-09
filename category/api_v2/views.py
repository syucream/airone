from collections.abc import Iterable
from typing import Any, cast

from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import filters, status, viewsets
from rest_framework.pagination import LimitOffsetPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.serializers import Serializer
from rest_framework.views import APIView

from airone.lib.access import Access, AccessPolicyMixin, DataRef, acl_scope, data_ref
from airone.lib.acl import ACLType
from airone.lib.drf import ObjectNotExistsError
from airone.lib.text import normalize_search_text
from category.api_v2.serializers import (
    CategoryCreateSerializer,
    CategoryListSerializer,
    CategoryUpdateSerializer,
)
from category.models import Category
from entity.models import Entity


class CategorySearchFilter(filters.SearchFilter):
    def filter_queryset(self, request: Request, queryset: Any, view: APIView) -> Any:
        terms = self.get_search_terms(request)
        if not terms:
            return queryset

        normalized_terms = [normalize_search_text(term) for term in terms]
        return [
            category
            for category in queryset
            if all(
                any(
                    term in normalize_search_text(value)
                    for value in [category.name, *(category.models.values_list("name", flat=True))]
                )
                for term in normalized_terms
            )
        ]


_LISTED_MODELS = data_ref(Entity, ACLType.Writable, "models", item_key="id")


def _changed_models(data: Any, view: Any) -> Iterable[Entity]:
    """Models an update attaches or detaches; the ones left in place are not edited."""
    category: Category = view.get_object()
    current = set(category.models.filter(is_active=True))
    listed = set(_LISTED_MODELS.resolve(data, view))
    return cast("set[Entity]", listed) ^ current


# Unreadable categories are hidden, so acting on one answers 404, not 403.
_READABLE = acl_scope()


class CategoryAPI(AccessPolicyMixin, viewsets.ModelViewSet[Category]):
    pagination_class = LimitOffsetPagination
    permission_classes = [IsAuthenticated]
    queryset = Category.objects.filter(is_active=True)
    access_policy = {
        "list": Access.listing(scope=_READABLE),
        "retrieve": Access.object(ACLType.Readable, scope=_READABLE),
        "create": Access.collection(
            data_refs=[_LISTED_MODELS], reason="any writer may create; attaching edits the models"
        ),
        "update": Access.object(
            ACLType.Writable,
            scope=_READABLE,
            data_refs=[DataRef(ACLType.Writable, _changed_models)],
        ),
        "destroy": Access.object(ACLType.Full, scope=_READABLE),
    }
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter, CategorySearchFilter]
    search_fields = ["name", "models__name"]
    ordering = ["-priority", "name"]

    def get_serializer_class(self) -> type[Serializer[Any]]:
        serializer: dict[str, type[Serializer[Any]]] = {
            "create": CategoryCreateSerializer,
            "update": CategoryUpdateSerializer,
        }
        return serializer.get(self.action, CategoryListSerializer)

    def destroy(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        category: Category = self.get_object()
        if not category.is_active:
            raise ObjectNotExistsError("specified entry has already been deleted")

        # delete specified category
        category.delete()

        return Response(status=status.HTTP_204_NO_CONTENT)
