import math
import uuid
from collections import Counter
from datetime import date, datetime
from typing import TYPE_CHECKING, Any, Optional, Union

from django.conf import settings
from django.db import models
from django.db.models import Count, QuerySet
from django.utils import timezone
from simple_history.models import HistoricalRecords

from acl.models import ACLBase
from airone.lib.acl import ACLObjType, ACLReader, ACLType
from airone.lib.types import AttrDefaultValue, AttrType
from category.models import Category
from webhook.models import Webhook

if TYPE_CHECKING:
    from entry.models import AttributeValue
    from user.models import User


class ItemNameType(models.TextChoices):
    USER = ("US", "USER")  # Specify Item name manually by user
    UUID = ("ID", "UUID")  # Specify Item name automatically by system using UUID
    ATTR = ("AT", "ATTR")  # Specify Item name automatically by system using Attribute


class EntityAttr(ACLBase):
    CUSTOM_DEFAULT_VALUE_TYPES = frozenset(
        {
            AttrType.STRING,
            AttrType.TEXT,
            AttrType.BOOLEAN,
            AttrType.NUMBER,
            AttrType.OBJECT,
            AttrType.ARRAY_OBJECT,
        }
    )

    # Attribute types whose values can be required to be unique among the Items of a Model.
    # Each of them holds a single scalar per Item, so equality between values is well defined.
    # This maps each type to the AttributeValue field that stores the value.
    UNIQUE_VALUE_FIELDS: dict[int, str] = {
        AttrType.STRING: "value",
        AttrType.NUMBER: "value",
        AttrType.DATE: "date",
        AttrType.DATETIME: "datetime",
        AttrType.OBJECT: "referral_id",
    }

    # This parameter is needed to make a relationship to the corresponding Entity at importing
    parent_entity = models.ForeignKey("Entity", related_name="attrs", on_delete=models.DO_NOTHING)

    type = models.IntegerField()
    is_mandatory = models.BooleanField(default=False)
    # When this is set, the v2 Item APIs (and what is built on their serializers, such as
    # import v2 and trigger actions) refuse a non-empty value that another active Item of
    # the parent Entity already has. Only types in UNIQUE_VALUE_FIELDS support it.
    is_unique = models.BooleanField(default=False)
    referral = models.ManyToManyField(
        ACLBase, default=[], blank=True, related_name="referred_attr_base"
    )
    index = models.IntegerField(default=0)

    # When this parameters set, all entries which are related to the parent_entity will be analyzed
    # at the dashboard of entity
    is_summarized = models.BooleanField(default=False)

    # When an entry is deleted, another entry that is referred from this Attribute will be delete,
    # if this parameter set.
    is_delete_in_chain = models.BooleanField(default=False)

    note = models.CharField(max_length=200, blank=True, default="")
    default_value = models.JSONField(null=True, blank=True, default=None)

    # Stores [{"value": str, "label": str}, ...] for SELECT / MULTI_SELECT types.
    # NULL for all other types.
    choices = models.JSONField(null=True, blank=True, default=None)

    history = HistoricalRecords(m2m_fields=[referral], excluded_fields=["status", "updated_time"])

    # These fields describes the configuration of specifying Item name from Attriute
    # Only used when ItemNameType.ATTR is selected for Entity.item_name_type
    name_order = models.IntegerField(default=0)
    name_prefix = models.CharField(max_length=20, blank=True, default="")
    name_postfix = models.CharField(max_length=20, blank=True, default="")

    # For object-like attribute types (OBJECT / NAMED_OBJECT / ARRAY_OBJECT /
    # ARRAY_NAMED_OBJECT). When set to a non-empty attr name, the value of that
    # attribute on the referred Entry is used as the display label instead of
    # Entry.name. Empty string means "fall back to Entry.name" (default).
    display_attr = models.CharField(max_length=200, blank=True, default="")

    def __init__(self, *args: Any, **kwargs: Any):
        super(ACLBase, self).__init__(*args, **kwargs)
        self.objtype = ACLObjType.EntityAttr

    def is_updated(
        self,
        name: str,
        is_mandatory: bool,
        is_delete_in_chain: bool,
        index: int,
        default_value: Any = None,
    ) -> bool:
        # checks each parameters that are different between current object parameters
        if (
            self.name != name
            or self.is_mandatory != is_mandatory
            or self.is_delete_in_chain != is_delete_in_chain
            or self.index != int(index)
            or self.default_value != default_value
        ):
            return True
        return False

    def is_referral_updated(self, refs: list[int]) -> bool:
        # checks each parameters that are different between current object parameters
        return sorted([x.id for x in self.referral.all()]) != sorted(refs)

    def referral_clear(self) -> None:
        # In order not to leave a historical record
        self.skip_history_when_saving = True
        try:
            self.referral.clear()
        finally:
            del self.skip_history_when_saving

    def add_referral(
        self, referral: Union["Entity", str, int, list[Union["Entity", str, int]]]
    ) -> None:
        adding_referral = None
        if isinstance(referral, list):
            for x in referral:
                if x:
                    self.add_referral(x)

        elif isinstance(referral, str):
            adding_referral = Entity.objects.filter(name=referral, is_active=True).first()

        elif isinstance(referral, int) and not isinstance(referral, bool):
            adding_referral = Entity.objects.filter(id=referral, is_active=True).first()

        elif isinstance(referral, Entity) and referral.is_active:
            adding_referral = referral

        # Add referral when a valid referral is passed
        if adding_referral:
            self.referral.add(adding_referral)

    def save(self, *args: Any, **kwargs: Any) -> None:
        max_attributes_per_entity: int | None = settings.MAX_ATTRIBUTES_PER_ENTITY
        if (
            max_attributes_per_entity
            and EntityAttr.objects.filter(parent_entity=self.parent_entity).count()
            >= max_attributes_per_entity
        ):
            raise RuntimeError("The number of attributes per entity is over the limit")
        return super().save(*args, **kwargs)

    def get_default_value(self) -> Any:
        """Returns custom default value if set, otherwise returns type-based default value"""
        if self.default_value is not None:
            return self.default_value
        return AttrDefaultValue.get(self.type, None)

    def validate_default_value(self, value: Any) -> bool:
        """Validates if the given value is valid for this attribute type as default value"""
        if value is None:
            return True  # None is always valid

        if self.type not in self.CUSTOM_DEFAULT_VALUE_TYPES:
            return False

        # Type-specific validation for supported types
        if self.type == AttrType.STRING or self.type == AttrType.TEXT:
            return isinstance(value, str)
        elif self.type == AttrType.BOOLEAN:
            return isinstance(value, bool)
        elif self.type == AttrType.NUMBER:
            # Only accept int/float types, but reject bool (bool is a subclass of int)
            if not isinstance(value, int | float) or isinstance(value, bool):
                return False
            # Reject NaN and Infinity values
            if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
                return False
            return True
        elif self.type == AttrType.OBJECT:
            return isinstance(value, int) and not isinstance(value, bool) and value > 0
        elif self.type == AttrType.ARRAY_OBJECT:
            return (
                isinstance(value, list)
                and all(
                    isinstance(item, int) and not isinstance(item, bool) and item > 0
                    for item in value
                )
                and len(value) == len(set(value))
            )

        return True

    @staticmethod
    def validate_default_object_referrals(
        attr_type: int, default_value: Any, referral_ids: list[int]
    ) -> None:
        """Validate object defaults against the active referred entities."""
        if default_value is None or attr_type not in (AttrType.OBJECT, AttrType.ARRAY_OBJECT):
            return

        from entry.models import Entry

        entry_ids = [default_value] if attr_type == AttrType.OBJECT else default_value
        valid_ids = set(
            Entry.objects.filter(
                id__in=entry_ids,
                is_active=True,
                schema_id__in=referral_ids,
            ).values_list("id", flat=True)
        )
        invalid_ids = [entry_id for entry_id in entry_ids if entry_id not in valid_ids]
        if invalid_ids:
            raise ValueError(
                "Object default entries must be active and belong to a referred entity: %s"
                % ", ".join(str(entry_id) for entry_id in invalid_ids)
            )

    @staticmethod
    def validate_choices(choices: Any) -> None:
        """Validates choices payload for SELECT / MULTI_SELECT types.

        Each choice must carry a non-empty `label`. The `value` is an internal
        identifier that the system auto-assigns; it may be omitted by the
        caller (new choice) but must be a non-empty unique string when present
        (referring to an existing choice for label rename / re-ordering).

        Raises ValueError when the payload is malformed.
        """
        if not isinstance(choices, list) or len(choices) == 0:
            raise ValueError("choices must be a non-empty list")

        present_values: list[str] = []
        labels: list[str] = []
        for c in choices:
            if not isinstance(c, dict):
                raise ValueError("each choice must be an object with a label")
            lb = c.get("label")
            if not isinstance(lb, str) or not lb:
                raise ValueError("choice 'label' must be a non-empty string")
            labels.append(lb)

            if "value" in c and c["value"] is not None:
                v = c["value"]
                if not isinstance(v, str) or not v:
                    raise ValueError("choice 'value' must be a non-empty string when given")
                present_values.append(v)

        if len(set(labels)) != len(labels):
            raise ValueError("choice 'label' must be unique")
        if len(set(present_values)) != len(present_values):
            raise ValueError("choice 'value' must be unique")

    @staticmethod
    def normalize_choices(choices: list[dict[str, Any]]) -> list[dict[str, str]]:
        """Assigns a UUID4-based `value` to every choice that lacks one.

        Called after `validate_choices` to materialise the immutable internal
        id for newly added entries while preserving the id of pre-existing
        entries (which carry their `value`).
        """
        normalised: list[dict[str, str]] = []
        for c in choices:
            value = c.get("value")
            if not value:
                value = uuid.uuid4().hex
            normalised.append({"value": value, "label": c["label"]})
        return normalised

    def get_choices_in_use(self) -> set[str]:
        """Returns the set of choice values currently referenced by latest AttributeValues.

        For SELECT, scans is_latest=True rows directly.
        For MULTI_SELECT, child rows have is_latest=False; traverse via parent_attrv.
        """
        from entry.models import AttributeValue

        in_use: set[str] = set()

        if self.type == AttrType.SELECT:
            in_use.update(
                AttributeValue.objects.filter(
                    parent_attr__schema=self,
                    data_type=AttrType.SELECT,
                    is_latest=True,
                )
                .exclude(value="")
                .values_list("value", flat=True)
            )
        elif self.type == AttrType.MULTI_SELECT:
            in_use.update(
                AttributeValue.objects.filter(
                    parent_attr__schema=self,
                    data_type=AttrType.MULTI_SELECT,
                    parent_attrv__is_latest=True,
                )
                .exclude(value="")
                .values_list("value", flat=True)
            )

        return in_use

    def _normalize_unique_value(self, value: Any) -> Any:
        """Converts an input value into the form stored in UNIQUE_VALUE_FIELDS[self.type].

        Returns None when the value is empty (or cannot be interpreted); empty values
        are never subject to the unique constraint, like NULL in a SQL UNIQUE index.
        The value is expected to have passed the type validation already.
        """
        try:
            match self.type:
                case AttrType.STRING:
                    return str(value) if value else None

                case AttrType.NUMBER:
                    if value is None or value == "":
                        return None
                    number = float(value)
                    # Attribute.add_value() stores numbers as str(float(value))
                    return str(number) if math.isfinite(number) else None

                case AttrType.DATE:
                    if isinstance(value, datetime):
                        return value.date()
                    if isinstance(value, date):
                        return value
                    if isinstance(value, str) and value:
                        return datetime.strptime(value, "%Y-%m-%d").date()

                case AttrType.DATETIME:
                    parsed: datetime | None = None
                    if isinstance(value, datetime):
                        parsed = value
                    elif isinstance(value, str) and value:
                        parsed = datetime.fromisoformat(value)
                    if parsed is not None and timezone.is_naive(parsed):
                        # Same interpretation as Django applies when saving a naive value
                        parsed = timezone.make_aware(parsed)
                    return parsed

                case AttrType.OBJECT:
                    if isinstance(value, ACLBase):
                        return value.id
                    if value and not isinstance(value, bool):
                        return int(value)

        except (TypeError, ValueError):
            pass

        return None

    def _get_latest_unique_values(self) -> QuerySet["AttributeValue"]:
        """Returns the latest values of this attribute among the active Items."""
        from entry.models import AttributeValue

        values = AttributeValue.objects.filter(
            parent_attr__schema=self,
            parent_attr__is_active=True,
            parent_attr__parent_entry__is_active=True,
            parent_attrv__isnull=True,
            is_latest=True,
        )
        if self.type == AttrType.OBJECT:
            # A reference to a deleted Item is shown as empty, so it is not a value
            values = values.filter(referral__is_active=True)
        return values

    def is_unique_value_used(self, value: Any, exclude_entry_id: int | None = None) -> bool:
        """Returns whether another active Item of the parent Entity already has the value.

        This works regardless of is_unique so that callers decide when to enforce it.
        """
        field = self.UNIQUE_VALUE_FIELDS.get(self.type)
        normalized = self._normalize_unique_value(value)
        if field is None or normalized is None:
            return False

        values = self._get_latest_unique_values().filter(**{field: normalized})
        if exclude_entry_id is not None:
            values = values.exclude(parent_attr__parent_entry_id=exclude_entry_id)

        if field == "value":
            # The DB collation may compare text case-insensitively, while the unique
            # constraint compares exactly. Use the DB only to narrow the candidates.
            return any(v == normalized for v in values.values_list("value", flat=True))

        return values.exists()

    def get_duplicated_values(self, limit: int = 5, user: Optional["User"] = None) -> list[str]:
        """Returns up to `limit` values that more than one active Item currently shares.

        This is used to refuse enabling is_unique on an attribute whose data already
        violates it. Values are returned as display strings. When `user` is given, a value
        that the user cannot read on any Item is replaced with a placeholder.
        """
        field = self.UNIQUE_VALUE_FIELDS.get(self.type)
        if field is None:
            return []

        values = self._get_latest_unique_values().filter(**{f"{field}__isnull": False})
        if field == "value":
            values = values.exclude(value="")

        candidates = (
            values.values(field)
            .annotate(count=Count("id"))
            .filter(count__gt=1)
            .order_by(field)
            .values_list(field, flat=True)
        )

        duplicated: list[Any] = []
        for candidate in candidates:
            if field == "value":
                # Confirm exact duplicates, see is_unique_value_used()
                counts = Counter(values.filter(value=candidate).values_list("value", flat=True))
                duplicated.extend(v for v, n in counts.items() if n > 1 and v not in duplicated)
            else:
                duplicated.append(candidate)
            if len(duplicated) >= limit:
                break
        duplicated = duplicated[:limit]

        if field == "referral_id":
            names = dict(ACLBase.objects.filter(id__in=duplicated).values_list("id", "name"))
            displayed = [names.get(x, str(x)) for x in duplicated]
        elif field in ("date", "datetime"):
            displayed = [x.isoformat() for x in duplicated]
        else:
            displayed = [str(x) for x in duplicated]

        if user is None or user.is_superuser:
            return displayed

        def _is_readable(value: Any) -> bool:
            holders = values.filter(**{field: value}).select_related(
                "parent_attr__schema__parent_entity", "parent_attr__parent_entry__schema"
            )
            return any(
                reader.has_permission(x.parent_attr, ACLType.Readable)
                for x in holders.iterator()
                if field != "value" or x.value == value
            )

        reader = ACLReader(user)
        return [
            text if _is_readable(value) else "(not permitted to read)"
            for value, text in zip(duplicated, displayed)
        ]


class Entity(ACLBase):
    STATUS_TOP_LEVEL = 1 << 0
    STATUS_CREATING = 1 << 1
    STATUS_EDITING = 1 << 2

    # This describes which Attribute types are selectable when itm_name_type is ATTR
    ITEM_NAME_SELECTABLE_TYPES = [AttrType.STRING, AttrType.OBJECT, AttrType.NUMBER, AttrType.DATE]

    note = models.CharField(max_length=200, blank=True)
    bulk_operations_readonly = models.BooleanField(default=False)

    # This indicates informatoin where to send request for notification
    webhooks = models.ManyToManyField(Webhook, default=[], related_name="registered_entity")

    history = HistoricalRecords(excluded_fields=["status", "updated_time"])

    # HistoricalRecords sets `_history_user` dynamically to pick up the acting user
    # for each save; declare it here so callers can assign without a type: ignore.
    _history_user: Optional["User"]

    # The Category that groups Models according to their purpose (which is defined by User)
    categories = models.ManyToManyField(Category, default=[], related_name="models")

    # Entities listed here are excluded from the "is referenced by others" check during deletion
    delete_chain_exclude_entities = models.ManyToManyField(
        "self",
        blank=True,
        symmetrical=False,
        related_name="excluded_from_delete_chain",
    )

    # This is a pattern for making Item that that is written by regex
    item_name_pattern = models.CharField(max_length=400, blank=True)

    # This represents how to specify Item name
    item_name_type = models.CharField(
        choices=ItemNameType.choices, max_length=10, default=ItemNameType.USER
    )

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.objtype = ACLObjType.Entity

    def save(self, *args: Any, **kwargs: Any) -> None:
        max_entities: int | None = settings.MAX_ENTITIES
        if max_entities and Entity.objects.count() >= max_entities:
            raise RuntimeError("The number of entities is over the limit")
        return super().save(*args, **kwargs)

    @classmethod
    def bulk_readonly_models(cls) -> models.QuerySet["Entity"]:
        return cls.objects.filter(is_active=True, bulk_operations_readonly=True)

    def is_available(self, name: str, exclude_item_ids: list[int] | None = None) -> bool:
        from entry.models import AliasEntry, Entry

        if exclude_item_ids is None:
            exclude_item_ids = []

        if (
            Entry.objects.filter(name=name, schema=self, is_active=True)
            .exclude(id__in=exclude_item_ids)
            .exists()
        ):
            return False
        if AliasEntry.objects.filter(name=name, entry__schema=self, entry__is_active=True).exists():
            return False
        return True
