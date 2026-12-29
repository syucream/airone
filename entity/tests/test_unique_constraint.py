import json
from unittest import mock

from rest_framework import status

from airone.lib.test import AironeViewTest
from airone.lib.types import AttrType
from entity import tasks
from entity.models import Entity, EntityAttr
from entry.models import Entry


@mock.patch("entity.tasks.create_entity_v2.delay", mock.Mock(side_effect=tasks.create_entity_v2))
@mock.patch("entity.tasks.edit_entity_v2.delay", mock.Mock(side_effect=tasks.edit_entity_v2))
class EntityAttrUniqueConstraintTest(AironeViewTest):
    """Tests for configuring EntityAttr.is_unique and its value lookup helpers."""

    def setUp(self):
        super().setUp()
        self.user = self.guest_login()
        self.ref_entity: Entity = self.create_entity(self.user, "ref")
        self.ref_entries: list[Entry] = [
            self.add_entry(self.user, "ref-%d" % i, self.ref_entity) for i in range(2)
        ]
        self.entity: Entity = self.create_entity(
            self.user,
            "entity",
            attrs=[
                {"name": "str", "type": AttrType.STRING},
                {"name": "num", "type": AttrType.NUMBER},
                {"name": "date", "type": AttrType.DATE},
                {"name": "datetime", "type": AttrType.DATETIME},
                {"name": "obj", "type": AttrType.OBJECT, "ref": self.ref_entity},
                {"name": "text", "type": AttrType.TEXT},
            ],
        )

    def _attr(self, name: str) -> EntityAttr:
        return self.entity.attrs.get(name=name, is_active=True)

    def _update_attr(self, attr_params: dict) -> object:
        return self.client.put(
            "/entity/api/v2/%d/" % self.entity.id,
            json.dumps({"attrs": [attr_params]}),
            "application/json",
        )

    def _error_messages(self, resp) -> list[str]:
        return [e["message"] for e in resp.json()["attrs"]["0"]["non_field_errors"]]

    def test_create_entity_with_unique_attr(self):
        params = {
            "name": "new-entity",
            "attrs": [{"name": "serial", "type": AttrType.STRING, "is_unique": True}],
        }
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

        entity = Entity.objects.get(name="new-entity", is_active=True)
        self.assertTrue(entity.attrs.get(name="serial").is_unique)

        resp = self.client.get("/entity/api/v2/%d/" % entity.id)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertTrue(resp.json()["attrs"][0]["is_unique"])

    def test_create_unique_attr_with_unsupported_type(self):
        params = {
            "name": "new-entity",
            "attrs": [{"name": "tags", "type": AttrType.ARRAY_STRING, "is_unique": True}],
        }
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            self._error_messages(resp),
            ["The type of attribute 'tags' does not support the unique constraint"],
        )

    def test_create_unique_attr_with_default_value(self):
        params = {
            "name": "new-entity",
            "attrs": [
                {
                    "name": "serial",
                    "type": AttrType.STRING,
                    "is_unique": True,
                    "default_value": "fixed",
                }
            ],
        }
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            self._error_messages(resp), ["Unique attribute 'serial' cannot have a default value"]
        )

        # An empty string default is the same as no default
        params["attrs"][0]["default_value"] = ""
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

    def test_enable_unique_without_duplicates(self):
        self.add_entry(self.user, "e1", self.entity, values={"str": "a"})
        self.add_entry(self.user, "e2", self.entity, values={"str": "b"})
        self.add_entry(self.user, "e3", self.entity, values={"str": ""})
        self.add_entry(self.user, "e4", self.entity, values={"str": ""})

        resp = self._update_attr({"id": self._attr("str").id, "is_unique": True})
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)
        self.assertTrue(self._attr("str").is_unique)

        # The flag can be disabled again without any check
        resp = self._update_attr({"id": self._attr("str").id, "is_unique": False})
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)
        self.assertFalse(self._attr("str").is_unique)

    def test_enable_unique_with_duplicates_is_refused(self):
        self.add_entry(self.user, "e1", self.entity, values={"str": "dup", "num": 1})
        self.add_entry(self.user, "e2", self.entity, values={"str": "dup", "num": 1.0})
        self.add_entry(self.user, "e3", self.entity, values={"str": "other", "num": 2})

        for attr_name, value in [("str", "dup"), ("num", "1.0")]:
            resp = self._update_attr({"id": self._attr(attr_name).id, "is_unique": True})
            self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertEqual(
                self._error_messages(resp),
                [
                    "The unique constraint of attribute '%s' cannot be enabled because some "
                    "items share the same value: %s" % (attr_name, value)
                ],
            )
            self.assertFalse(self._attr(attr_name).is_unique)

    def test_enable_unique_does_not_reveal_unreadable_values(self):
        for i, (value, is_public) in enumerate(
            [("open", True), ("open", True), ("secret", False), ("secret", False)]
        ):
            entry = self.add_entry(self.user, "e%d" % i, self.entity, values={"str": value})
            Entry.objects.filter(id=entry.id).update(is_public=is_public)

        resp = self._update_attr({"id": self._attr("str").id, "is_unique": True})
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        [message] = self._error_messages(resp)
        self.assertTrue(
            message.endswith("share the same value: open, (not permitted to read)"), message
        )

    def test_enable_unique_ignores_deleted_items_and_old_values(self):
        e1 = self.add_entry(self.user, "e1", self.entity, values={"str": "dup"})
        e2 = self.add_entry(self.user, "e2", self.entity, values={"str": "dup"})
        e3 = self.add_entry(self.user, "e3", self.entity, values={"str": "dup"})

        # e2 no longer has the value and e3 is deleted
        e2.attrs.get(schema=self._attr("str")).add_value(self.user, "changed")
        e3.delete()

        self.assertEqual(self._attr("str").get_duplicated_values(), [])
        resp = self._update_attr({"id": self._attr("str").id, "is_unique": True})
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)
        self.assertTrue(e1.is_active)

    def test_enable_unique_for_unsupported_type_is_refused(self):
        resp = self._update_attr({"id": self._attr("text").id, "is_unique": True})
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            self._error_messages(resp),
            ["The type of attribute 'text' does not support the unique constraint"],
        )

    def test_set_default_value_on_unique_attr_is_refused(self):
        attr = self._attr("str")
        attr.is_unique = True
        attr.save()

        resp = self._update_attr({"id": attr.id, "default_value": "fixed"})
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            self._error_messages(resp), ["Unique attribute 'str' cannot have a default value"]
        )

    def test_enable_unique_on_attr_with_default_value_is_refused(self):
        attr = self._attr("num")
        attr.default_value = 10
        attr.save()

        resp = self._update_attr({"id": attr.id, "is_unique": True})
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            self._error_messages(resp), ["Unique attribute 'num' cannot have a default value"]
        )

        # Clearing the default value at the same time is allowed
        resp = self._update_attr({"id": attr.id, "is_unique": True, "default_value": None})
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)
        self.assertTrue(self._attr("num").is_unique)

    def test_add_unique_attr_to_existing_entity(self):
        resp = self._update_attr({"name": "serial", "type": AttrType.STRING, "is_unique": True})
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)
        self.assertTrue(self._attr("serial").is_unique)

    def test_delete_attr_while_enabling_unique(self):
        self.add_entry(self.user, "e1", self.entity, values={"str": "dup"})
        self.add_entry(self.user, "e2", self.entity, values={"str": "dup"})

        resp = self._update_attr(
            {"id": self._attr("str").id, "is_unique": True, "is_deleted": True}
        )
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)
        self.assertFalse(self.entity.attrs.filter(name="str", is_active=True).exists())

    def test_references_to_deleted_items_are_not_values(self):
        self.add_entry(self.user, "e1", self.entity, values={"obj": self.ref_entries[0].id})
        self.add_entry(self.user, "e2", self.entity, values={"obj": self.ref_entries[0].id})
        self.assertEqual(self._attr("obj").get_duplicated_values(), ["ref-0"])

        self.ref_entries[0].delete()
        self.assertEqual(self._attr("obj").get_duplicated_values(), [])
        resp = self._update_attr({"id": self._attr("obj").id, "is_unique": True})
        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)

    def test_get_duplicated_values_for_each_type(self):
        values = {
            "str": "dup",
            "num": 3,
            "date": "2026-12-11",
            "datetime": "2026-12-11T10:00:00+09:00",
            "obj": self.ref_entries[0].id,
        }
        self.add_entry(self.user, "e1", self.entity, values=values)
        self.add_entry(self.user, "e2", self.entity, values=values)

        self.assertEqual(self._attr("str").get_duplicated_values(), ["dup"])
        self.assertEqual(self._attr("num").get_duplicated_values(), ["3.0"])
        self.assertEqual(self._attr("date").get_duplicated_values(), ["2026-12-11"])
        self.assertEqual(
            self._attr("datetime").get_duplicated_values(), ["2026-12-11T01:00:00+00:00"]
        )
        self.assertEqual(self._attr("obj").get_duplicated_values(), ["ref-0"])
        self.assertEqual(self._attr("text").get_duplicated_values(), [])

    def test_get_duplicated_values_compares_strings_exactly(self):
        # The DB collation may treat these as equal, but they are distinct values
        self.add_entry(self.user, "e1", self.entity, values={"str": "abc"})
        self.add_entry(self.user, "e2", self.entity, values={"str": "ABC"})
        self.assertEqual(self._attr("str").get_duplicated_values(), [])

        self.add_entry(self.user, "e3", self.entity, values={"str": "ABC"})
        self.assertEqual(self._attr("str").get_duplicated_values(), ["ABC"])

    def test_get_duplicated_values_limit(self):
        for i in range(4):
            self.add_entry(self.user, "a%d" % i, self.entity, values={"str": "v%d" % (i // 2)})
        self.assertEqual(self._attr("str").get_duplicated_values(), ["v0", "v1"])
        self.assertEqual(self._attr("str").get_duplicated_values(limit=1), ["v0"])

    def test_is_unique_value_used(self):
        entry = self.add_entry(
            self.user,
            "e1",
            self.entity,
            values={
                "str": "abc",
                "num": 3,
                "date": "2026-12-11",
                "datetime": "2026-12-11T10:00:00+09:00",
                "obj": self.ref_entries[0].id,
            },
        )

        cases = [
            ("str", "abc", True),
            ("str", "ABC", False),
            ("str", "", False),
            ("str", None, False),
            ("num", 3, True),
            ("num", "3.0", True),
            ("num", 3.5, False),
            ("num", None, False),
            ("date", "2026-12-11", True),
            ("date", "2026-12-12", False),
            ("datetime", "2026-12-11T01:00:00+00:00", True),
            ("datetime", "2026-12-11T10:00:00", True),  # naive means the local time zone
            ("datetime", "2026-12-11T10:00:00+00:00", False),
            ("obj", self.ref_entries[0].id, True),
            ("obj", str(self.ref_entries[0].id), True),
            ("obj", self.ref_entries[0], True),
            ("obj", self.ref_entries[1].id, False),
            ("obj", None, False),
            ("text", "anything", False),
        ]
        for attr_name, value, expected in cases:
            with self.subTest(attr=attr_name, value=value):
                self.assertEqual(self._attr(attr_name).is_unique_value_used(value), expected)

        # The item that has the value can be excluded, e.g. when it is the one being updated
        self.assertFalse(self._attr("str").is_unique_value_used("abc", exclude_entry_id=entry.id))

        # Values of deleted items are not counted
        entry.delete()
        self.assertFalse(self._attr("str").is_unique_value_used("abc"))
