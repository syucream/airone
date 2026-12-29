import json
from unittest import mock

import yaml
from rest_framework import status

from airone.lib.acl import ACLType
from airone.lib.test import AironeViewTest
from airone.lib.types import AttrType
from common.tests.compat import post_import
from entity.models import Entity, EntityAttr
from entry import tasks
from entry.api_v2.serializers import EntryUpdateSerializer
from entry.models import Attribute, AttributeValue, Entry
from job.models import Job, JobOperation, JobStatus


@mock.patch("entry.tasks.create_entry_v2.delay", mock.Mock(side_effect=tasks.create_entry_v2))
@mock.patch("entry.tasks.edit_entry_v2.delay", mock.Mock(side_effect=tasks.edit_entry_v2))
class EntryUniqueValueTest(AironeViewTest):
    """Tests that the v2 Item APIs reject values that violate EntityAttr.is_unique."""

    def setUp(self):
        super().setUp()
        self.user = self.guest_login()
        self.ref_entity: Entity = self.create_entity(self.user, "ref")
        self.ref_entry: Entry = self.add_entry(self.user, "ref-0", self.ref_entity)
        self.entity: Entity = self.create_entity(
            self.user,
            "entity",
            attrs=[
                {"name": "serial", "type": AttrType.STRING},
                {"name": "num", "type": AttrType.NUMBER},
                {"name": "obj", "type": AttrType.OBJECT, "ref": self.ref_entity},
                {"name": "note", "type": AttrType.STRING},
            ],
        )
        for name in ["serial", "num", "obj"]:
            EntityAttr.objects.filter(parent_entity=self.entity, name=name).update(is_unique=True)
        self.existing: Entry = self.add_entry(
            self.user,
            "existing",
            self.entity,
            values={"serial": "SN-1", "num": 1, "obj": self.ref_entry.id, "note": "n"},
        )

    def _attr(self, name: str) -> EntityAttr:
        return self.entity.attrs.get(name=name, is_active=True)

    def _create(self, name: str, values: dict) -> object:
        params = {
            "name": name,
            "attrs": [{"id": self._attr(k).id, "value": v} for k, v in values.items()],
        }
        return self.client.post(
            "/entity/api/v2/%d/entries/" % self.entity.id, json.dumps(params), "application/json"
        )

    def _update(self, entry: Entry, values: dict) -> object:
        params = {"attrs": [{"id": self._attr(k).id, "value": v} for k, v in values.items()]}
        return self.client.put(
            "/entry/api/v2/%d/" % entry.id, json.dumps(params), "application/json"
        )

    def _assert_duplicated(self, resp, attr_name: str) -> None:
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            resp.json(),
            {
                "non_field_errors": [
                    {
                        "code": "AE-250000",
                        "message": "attrs id(%d) - the value of '%s' must be unique, "
                        "but another item already has it" % (self._attr(attr_name).id, attr_name),
                    }
                ]
            },
        )

    def test_create_with_duplicated_value(self):
        for attr_name, value in [
            ("serial", "SN-1"),
            ("num", "1.0"),
            ("num", True),  # stored as 1.0
            ("obj", self.ref_entry.id),
        ]:
            with self.subTest(attr=attr_name):
                resp = self._create("new", {attr_name: value})
                self._assert_duplicated(resp, attr_name)
        self.assertFalse(Entry.objects.filter(name="new").exists())

    def test_create_with_unique_or_empty_value(self):
        resp = self._create("new1", {"serial": "SN-2", "num": 2, "obj": None})
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

        # Empty values are not subject to the constraint
        resp = self._create("new2", {"serial": "", "num": None})
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)
        resp = self._create("new3", {"serial": ""})
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

        # Values are compared exactly, not by the case-insensitive DB collation
        resp = self._create("new4", {"serial": "sn-1"})
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

        self.assertEqual(
            Entry.objects.filter(name__startswith="new", schema=self.entity).count(), 4
        )

    def test_create_with_value_of_deleted_item(self):
        self.existing.delete()
        resp = self._create("new", {"serial": "SN-1"})
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

    def test_update_to_duplicated_value(self):
        other = self.add_entry(self.user, "other", self.entity, values={"serial": "SN-2"})
        resp = self._update(other, {"serial": "SN-1"})
        self._assert_duplicated(resp, "serial")
        self.assertEqual(other.get_attrv("serial").value, "SN-2")

    def test_value_of_unwritable_attribute_is_ignored(self):
        # The value is not saved, so whether it is a duplicate must not be reported either
        other = self.add_entry(self.user, "other", self.entity, values={"serial": "SN-2"})
        Attribute.objects.filter(parent_entry=other, schema=self._attr("serial")).update(
            is_public=False, default_permission=ACLType.Readable.id
        )
        resp = self._update(other, {"serial": "SN-1", "note": "changed"})
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(other.get_attrv("serial").value, "SN-2")
        self.assertEqual(other.get_attrv("note").value, "changed")

        # An inactive attribute is restored with its own permission when saving
        Attribute.objects.filter(parent_entry=other, schema=self._attr("serial")).update(
            is_active=False
        )
        resp = self._update(other, {"serial": "SN-1"})
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(other.get_attrv("serial").value, "SN-2")

        # An attribute that the item doesn't have yet is created under the item when saving
        unwritable = self.add_entry(self.user, "unwritable", self.entity)
        AttributeValue.objects.filter(parent_attr__parent_entry=unwritable).delete()
        unwritable.attrs.filter(schema=self._attr("serial")).delete()
        Entry.objects.filter(id=unwritable.id).update(
            is_public=False, default_permission=ACLType.Readable.id
        )
        serializer = EntryUpdateSerializer(
            instance=Entry.objects.get(id=unwritable.id),
            data={"attrs": [{"id": self._attr("serial").id, "value": "SN-1"}]},
            context={"_user": self.user},
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)

        EntityAttr.objects.filter(id=self._attr("serial").id).update(
            is_public=False, default_permission=ACLType.Readable.id
        )
        resp = self._create("new", {"serial": "SN-1"})
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)
        self.assertNotEqual(Entry.objects.get(name="new").get_attrv("serial").value, "SN-1")

    def test_update_keeping_own_value(self):
        # Sending the item's own current value along with other changes is allowed
        resp = self._update(self.existing, {"serial": "SN-1", "num": 1, "note": "changed"})
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(self.existing.get_attrv("note").value, "changed")

    def test_update_unchanged_value_that_already_collides(self):
        # A collision written while the constraint was disabled does not block
        # updating other attributes of the item, but it cannot be newly written.
        EntityAttr.objects.filter(id=self._attr("serial").id).update(is_unique=False)
        legacy = self.add_entry(self.user, "legacy", self.entity, values={"serial": "SN-1"})
        EntityAttr.objects.filter(id=self._attr("serial").id).update(is_unique=True)

        resp = self._update(legacy, {"serial": "SN-1", "note": "changed"})
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

        other = self.add_entry(self.user, "other", self.entity, values={"serial": "SN-2"})
        resp = self._update(other, {"serial": "SN-1"})
        self._assert_duplicated(resp, "serial")

    def test_value_is_not_checked_when_constraint_is_disabled(self):
        EntityAttr.objects.filter(parent_entity=self.entity).update(is_unique=False)
        resp = self._create("new", {"serial": "SN-1", "num": 1, "obj": self.ref_entry.id})
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

    @mock.patch(
        "entry.tasks.import_entries_v2.delay", mock.Mock(side_effect=tasks.import_entries_v2)
    )
    def test_import_rejects_duplicated_values(self):
        data = [
            {
                "entity": "entity",
                "entries": [
                    {"name": "imported-1", "attrs": [{"name": "serial", "value": "SN-1"}]},
                    {"name": "imported-2", "attrs": [{"name": "serial", "value": "SN-9"}]},
                    # Collides with the item imported just before it
                    {"name": "imported-3", "attrs": [{"name": "serial", "value": "SN-9"}]},
                ],
            }
        ]
        resp = post_import(self, "/entry/api/v2/import/", yaml.dump(data), "application/yaml")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        job = Job.objects.get(operation=JobOperation.IMPORT_ENTRY_V2)
        self.assertEqual(job.status, JobStatus.WARNING)
        serial_id = self._attr("serial").id
        self.assertEqual(
            job.text,
            "\n".join(
                [
                    "Successfully imported: 1, Requested: 3",
                    "Failed import Entry: [imported-1: attrs id(%d) - the value of 'serial' "
                    "must be unique, but another item already has it]" % serial_id,
                    "Failed import Entry: [imported-3: attrs id(%d) - the value of 'serial' "
                    "must be unique, but another item already has it]" % serial_id,
                ]
            ),
        )
        self.assertEqual(
            list(
                Entry.objects.filter(name__startswith="imported", is_active=True).values_list(
                    "name", flat=True
                )
            ),
            ["imported-2"],
        )
