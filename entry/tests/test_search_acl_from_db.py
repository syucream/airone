import json

from django.db import connection
from django.test.utils import CaptureQueriesContext

from airone.lib.acl import ACLType
from airone.lib.elasticsearch import AttrHint
from airone.lib.test import AironeViewTest
from airone.lib.types import AttrType
from entity.models import EntityAttr
from entry.models import Attribute, Entry
from entry.services import AdvancedSearchService
from role.models import Role


class SearchACLFromDBTest(AironeViewTest):
    """The ACL is changed without updating the search index in all of these tests."""

    def setUp(self):
        super().setUp()
        self.admin = self.admin_login()
        self.entity = self.create_entity(
            self.admin,
            "entity",
            attrs=[
                {"name": "secret", "type": AttrType.STRING},
                {"name": "open", "type": AttrType.STRING},
            ],
        )
        self.item = self.add_item("item")
        self.guest = self.guest_login()

    def add_item(self, name):
        return self.add_entry(
            self.admin, name, self.entity, values={"secret": "S3CRET", "open": "hello"}
        )

    def restrict(self, obj, default_permission=ACLType.Nothing):
        obj.is_public = False
        obj.default_permission = default_permission.id
        obj.save()

    def search(self, user=None):
        return AdvancedSearchService.search_entries(
            user or self.guest,
            [str(self.entity.id)],
            [AttrHint(name="secret"), AttrHint(name="open")],
        ).ret_values

    def grant(self, obj):
        role = Role.objects.create(name="role-%s" % obj.id)
        role.users.add(self.guest)
        role.permissions.add(obj.readable)

    def test_item_restricted_after_indexing(self):
        self.restrict(self.item)

        [result] = self.search()
        self.assertEqual(result.entry["name"], "item")
        self.assertFalse(result.is_readable)
        self.assertEqual(result.attrs, {})

        [result] = self.search(self.admin)
        self.assertEqual(result.attrs["secret"]["value"], "S3CRET")

    def test_attribute_restricted_after_indexing(self):
        self.restrict(self.item.attrs.get(schema__name="secret"))

        [result] = self.search()
        self.assertTrue(result.is_readable)
        self.assertEqual(
            result.attrs["secret"], {"type": AttrType.STRING.value, "is_readable": False}
        )
        self.assertEqual(result.attrs["open"]["value"], "hello")

        [result] = self.search(self.admin)
        self.assertEqual(result.attrs["secret"]["value"], "S3CRET")

    def test_permission_granted_by_role_or_default(self):
        attr = self.item.attrs.get(schema__name="secret")
        for obj in (self.item, attr):
            self.restrict(obj)
            self.grant(obj)
        [result] = self.search()
        self.assertEqual(result.attrs["secret"]["value"], "S3CRET")

        Role.objects.all().delete()
        for obj in (self.item, attr):
            self.restrict(obj, ACLType.Readable)
        [result] = self.search()
        self.assertEqual(result.attrs["secret"]["value"], "S3CRET")

    def test_value_of_replaced_attribute_does_not_leak(self):
        """The index has the value of a restricted attribute whose name was taken over."""

        def delete(schema):
            schema.delete()

        def rename(schema):
            schema.name = "renamed"
            schema.save()

        for replace in (delete, rename):
            with self.subTest(replace=replace.__name__):
                item = self.add_item("item-%s" % replace.__name__)
                old_schema = self.entity.attrs.get(name="secret", is_active=True)
                self.restrict(item.attrs.get(schema=old_schema))
                replace(old_schema)
                new_schema = EntityAttr.objects.create(
                    name="secret",
                    type=AttrType.STRING,
                    created_user=self.admin,
                    parent_entity=self.entity,
                )

                def search_secret():
                    [attr] = [
                        x.attrs["secret"] for x in self.search() if x.entry["name"] == item.name
                    ]
                    return attr

                hidden = {"type": AttrType.STRING.value, "is_readable": True}
                self.assertEqual(search_secret(), hidden)

                # An up-to-date index has a blank value, which is returned as such.
                Entry.objects.get(id=item.id).register_es()
                self.assertEqual(search_secret(), {**hidden, "value": ""})

                attr = item.add_attribute_from_base(new_schema, self.admin)
                attr.add_value(self.admin, "public")
                Entry.objects.get(id=item.id).register_es()
                self.assertEqual(search_secret(), {**hidden, "value": "public"})

    def test_value_of_attribute_with_swapped_name_does_not_leak(self):
        """The name-based search of API v1 finds the old value under the name of another one."""
        secret, public = (self.entity.attrs.get(name=x) for x in ("secret", "open"))
        self.restrict(self.item.attrs.get(schema=secret))
        for schema, name in ((secret, "tmp"), (public, "secret"), (secret, "open")):
            schema.name = name
            schema.save()

        [result] = self.search()
        self.assertEqual(
            result.attrs,
            {
                "secret": {"type": AttrType.STRING.value, "is_readable": True},
                "open": {"type": AttrType.STRING.value, "is_readable": False},
            },
        )

        Entry.objects.get(id=self.item.id).register_es()
        [result] = self.search()
        self.assertEqual(result.attrs["secret"]["value"], "hello")
        self.assertNotIn("value", result.attrs["open"])

    def test_zero_of_replaced_attribute_does_not_leak(self):
        entity = self.create_entity(
            self.admin, "numbers", attrs=[{"name": "secret", "type": AttrType.NUMBER}]
        )
        item = self.add_entry(self.admin, "number", entity, values={"secret": 0})
        schema = entity.attrs.get(name="secret")

        def search_secret():
            [result] = AdvancedSearchService.search_entries(
                self.guest, [str(entity.id)], [AttrHint(name="secret")]
            ).ret_values
            return result.attrs["secret"]

        self.assertEqual(search_secret()["value"], 0)
        self.restrict(item.attrs.get(schema=schema))

        schema.delete()
        EntityAttr.objects.create(
            name="secret", type=AttrType.NUMBER, created_user=self.admin, parent_entity=entity
        )
        self.assertNotIn("value", search_secret())

    def test_v2_api_hides_value_restricted_after_indexing(self):
        self.restrict(self.item.attrs.get(schema__name="secret"))

        resp = self.client.post(
            "/entry/api/v2/advanced_search/",
            json.dumps({"entities": [self.entity.id], "attrinfo": [{"name": "secret"}]}),
            "application/json",
        )
        self.assertEqual(resp.status_code, 200)
        [result] = resp.json()["values"]
        self.assertEqual(
            result["attrs"]["secret"],
            {"type": AttrType.STRING.value, "is_readable": False, "value": None},
        )

    def test_v1_apis_hide_values_restricted_after_indexing(self):
        """Hits and their count stay the same. Only the unreadable values are left out."""

        def search():
            resp = self.client.post(
                "/api/v1/entry/search",
                json.dumps(
                    {
                        "entities": [self.entity.id],
                        "attrinfo": [{"name": "secret", "keyword": "S3CRET"}, {"name": "open"}],
                    }
                ),
                "application/json",
            )
            self.assertEqual(resp.status_code, 200)
            return resp.json()["result"]

        def search_chain():
            resp = self.client.post(
                "/api/v1/entry/search_chain",
                json.dumps(
                    {
                        "entities": [self.entity.id],
                        "attrs": [{"name": "secret", "value": "S3CRET"}],
                    }
                ),
                "application/json",
            )
            self.assertEqual(resp.status_code, 200)
            return resp.json()

        apis = (search, search_chain)
        before = [api() for api in apis]
        for result in before:
            self.assertEqual(result["ret_count"], 1)
            self.assertEqual(result["ret_values"][0]["attrs"]["secret"]["value"], "S3CRET")

        self.restrict(self.item.attrs.get(schema__name="secret"))
        for api, expected in zip(apis, before):
            with self.subTest(api=api.__name__, restricted="attribute"):
                expected["ret_values"][0]["attrs"]["secret"] = {
                    "type": AttrType.STRING.value,
                    "is_readable": False,
                }
                self.assertEqual(api(), expected)

        self.restrict(self.item)
        for api, expected in zip(apis, before):
            with self.subTest(api=api.__name__, restricted="item"):
                expected["ret_values"][0].update({"attrs": {}, "is_readable": False})
                self.assertEqual(api(), expected)

    def test_index_has_no_permission_information(self):
        document = self.item.get_es_document()
        for obj in (self.item, self.item.attrs.get(schema__name="secret")):
            self.restrict(obj)
        self.assertEqual(Entry.objects.get(id=self.item.id).get_es_document(), document)
        self.assertNotIn("is_readable", json.dumps(document))

    def test_queries_do_not_grow_with_restricted_items(self):
        for obj in (self.item, self.item.attrs.get(schema__name="secret")):
            self.restrict(obj)
            self.grant(obj)
        with CaptureQueriesContext(connection) as small:
            self.assertEqual(len(self.search()), 1)

        role = Role.objects.first()
        for i in range(10):
            item = self.add_item("item-%d" % i)
            for obj in (item, item.attrs.get(schema__name="secret")):
                self.restrict(obj)
                role.permissions.add(obj.readable)
        with CaptureQueriesContext(connection) as large:
            results = self.search()
        self.assertEqual([x.attrs["secret"]["value"] for x in results], ["S3CRET"] * 11)
        self.assertEqual(len(large), len(small))

        self.assertEqual(Attribute.objects.filter(is_public=False).count(), 11)
