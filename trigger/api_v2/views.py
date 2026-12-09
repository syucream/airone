from typing import Any

from django.db.models import QuerySet
from rest_framework import serializers, status, viewsets
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from airone.lib.access import Access, AccessPolicyMixin, acl_scope, data_ref
from airone.lib.acl import ACLType
from entity.models import Entity
from trigger.api_v2.serializers import (
    TriggerParentCreateSerializer,
    TriggerParentSerializer,
    TriggerParentUpdateSerializer,
)
from trigger.models import TriggerParent


def _model_of(trigger: TriggerParent) -> Entity:
    return trigger.entity


# A trigger carries no ACL: it is governed by the model it belongs to.
_NAMED_MODEL = data_ref(Entity, ACLType.Writable, "entity_id")


class TriggerAPI(AccessPolicyMixin, viewsets.ModelViewSet[TriggerParent]):
    pagination_class = PageNumberPagination
    permission_classes = [IsAuthenticated]
    access_policy = {
        "list": Access.listing(scope=acl_scope("entity")),
        "retrieve": Access.object(ACLType.Readable, via=_model_of),
        "create": Access.collection(data_refs=[_NAMED_MODEL], reason="governed by the named model"),
        "update": Access.object(ACLType.Writable, via=_model_of, data_refs=[_NAMED_MODEL]),
        "destroy": Access.object(ACLType.Writable, via=_model_of),
    }
    filterset_fields = ["entity__is_active"]

    def get_serializer_class(self) -> type[serializers.Serializer[Any]]:
        serializer: dict[str, type[serializers.Serializer[Any]]] = {
            "update": TriggerParentUpdateSerializer,
            "create": TriggerParentCreateSerializer,
        }
        return serializer.get(self.action, TriggerParentSerializer)

    def get_queryset(self) -> QuerySet[TriggerParent]:
        filters: dict[str, Any] = {
            "entity__is_active": True,
        }

        # add parameter to filter specified entity
        filter_entity_id = self.request.query_params.get("entity_id")
        if filter_entity_id:
            filters["entity__id"] = filter_entity_id

        return TriggerParent.objects.filter(**filters)

    def destroy(self, request: Request, pk: int | str) -> Response:
        trigger_parent = TriggerParent.objects.filter(pk=pk).last()
        if trigger_parent:
            # delete TriggerConditions, TriggerActions and TriggerActionValues that
            # are related with this TriggerParent
            trigger_parent.clear()

            # delete this TriggerParent
            trigger_parent.delete()

        return Response(status=status.HTTP_204_NO_CONTENT)
