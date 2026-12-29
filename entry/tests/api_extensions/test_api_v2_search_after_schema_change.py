"""Editing a model doesn't re-index its items, so search has to work with outdated documents."""

import json
from typing import Any
from unittest.mock import Mock, patch

from airone.lib.acl import ACLType
from airone.lib.elasticsearch import ESS, AttrHint, FilterKey
from airone.lib.types import AttrType
from entity.models import Entity, EntityAttr
from entry import tasks
from entry.api_v2.serializers import AdvancedSearchJoinAttrInfo
from entry.models import Entry
from entry.services import AdvancedSearchService
from entry.tests.api.test_api_v2 import BaseViewTest
from job.models import Job


class SearchAfterSchemaChangeTest(BaseViewTest):
    def setUp(self) -> None:
        super().setUp()
        self.model: Entity = self.create_entity(
            self.user,
            "server",
            attrs=[
                {"name": "os", "type": AttrType.STRING},
                {"name": "memo", "type": AttrType.STRING},
            ],
        )
        for name, os, memo in (
            ("item1", "linux", "windows"),
            ("item2", "linux", "z"),
            ("item3", "windows", "linux"),
            ("item4", "", "y"),
        ):
            self.add_entry(self.user, name, self.model, values={"os": os, "memo": memo})

    def _rename(self, attr: EntityAttr, name: str) -> None:
        attr.name = name
        attr.save(update_fields=["name"])

    def _index_without_schema_id(self, model: Entity) -> None:
        """Replace documents with ones in the format from before attr.schema_id existed"""
        es = ESS()
        for entry in Entry.objects.filter(schema=model, is_active=True):
            document = entry.get_es_document()
            for attr in document["attr"]:
                del attr["schema_id"]
            es.index_entry(entry.id, document)
        es.refresh_index()

    def _search(self, attrinfo: list[dict[str, Any]], **params: Any) -> list[dict[str, Any]]:
        resp = self.client.post(
            "/entry/api/v2/advanced_search/",
            json.dumps({"entities": [self.model.id], "attrinfo": attrinfo, **params}),
            "application/json",
        )
        self.assertEqual(resp.status_code, 200)
        values: list[dict[str, Any]] = resp.json()["values"]
        return values

    def _names(self, attrinfo: list[dict[str, Any]], **params: Any) -> list[str]:
        return [x["entry"]["name"] for x in self._search(attrinfo, **params)]

    def test_renamed_attribute(self) -> None:
        self._rename(self.model.attrs.get(name="os"), "platform")

        for is_output_all in (False, True):
            with self.subTest(is_output_all=is_output_all):
                item1 = self._search([{"name": "platform"}], is_output_all=is_output_all)[0]
                self.assertEqual(item1["attrs"]["platform"]["value"], {"as_string": "linux"})
                self.assertNotIn("os", item1["attrs"])

        for hint, expected in (
            ({"keyword": "linux"}, ["item1", "item2"]),
            ({"filter_key": FilterKey.EMPTY}, ["item4"]),
            ({"filter_key": FilterKey.NON_EMPTY}, ["item1", "item2", "item3"]),
            ({"filter_key": FilterKey.DUPLICATED}, ["item1", "item2"]),
            (
                {"filter_key": FilterKey.TEXT_NOT_CONTAINED, "keyword": "linux"},
                ["item3", "item4"],
            ),
        ):
            with self.subTest(hint=hint):
                self.assertEqual(self._names([{"name": "platform", **hint}]), expected)

        self.assertEqual(
            self._names(
                [{"name": "platform"}], sort={"target_attrname": "platform", "order": "desc"}
            ),
            ["item3", "item1", "item2", "item4"],
        )

    def test_swapped_attribute_names(self) -> None:
        os = self.model.attrs.get(name="os")
        memo = self.model.attrs.get(name="memo")
        self._rename(os, "memo")
        self._rename(memo, "os")

        (item3,) = self._search([{"name": "os", "keyword": "linux"}])
        self.assertEqual(item3["entry"]["name"], "item3")
        self.assertEqual(item3["attrs"]["os"]["value"], {"as_string": "linux"})
        self.assertEqual(item3["attrs"]["memo"]["value"], {"as_string": "windows"})

    @patch("entry.tasks.delete_entry_v2.delay", Mock(side_effect=tasks.delete_entry_v2))
    def test_bulk_delete_after_swapping_attribute_names(self) -> None:
        os = self.model.attrs.get(name="os")
        memo = self.model.attrs.get(name="memo")
        self._rename(os, "memo")
        self._rename(memo, "os")

        attrinfo = [{"name": "os", "filterKey": str(FilterKey.TEXT_CONTAINED), "keyword": "linux"}]
        item4 = Entry.objects.get(name="item4", schema=self.model)
        resp = self.client.delete(
            "/entry/api/v2/bulk_delete/?ids=%d&isAll=true&attrinfo=%s"
            % (item4.id, json.dumps(attrinfo))
        )
        self.assertEqual(resp.status_code, 204)
        self.assertEqual(
            set(
                Entry.objects.filter(schema=self.model, is_active=True).values_list(
                    "name", flat=True
                )
            ),
            {"item1", "item2"},
        )

    def test_attribute_recreated_with_the_same_name(self) -> None:
        self.model.attrs.get(name="os").delete()
        self.assertEqual(self._names([{"name": "os", "keyword": "linux"}]), [])

        EntityAttr.objects.create(
            name="os", type=AttrType.NUMBER, parent_entity=self.model, created_user=self.user
        )
        self.assertEqual(self._names([{"name": "os", "keyword": "linux"}]), [])
        self.assertEqual(
            self._search([{"name": "os"}])[0]["attrs"]["os"],
            {"type": AttrType.NUMBER, "is_readable": True, "value": None},
        )

    def test_same_attribute_name_in_multiple_models(self) -> None:
        other: Entity = self.create_entity(
            self.user, "vm", attrs=[{"name": "platform", "type": AttrType.STRING}]
        )
        self.add_entry(self.user, "vm1", other, values={"platform": "linux"})
        self.add_entry(self.user, "vm2", other, values={"platform": "windows"})
        self._rename(self.model.attrs.get(name="os"), "platform")

        models = [self.model.id, other.id]
        self.assertEqual(
            self._names([{"name": "platform", "keyword": "linux"}], entities=models),
            ["item1", "item2", "vm1"],
        )
        # A value counts as duplicated even if the items belong to different models
        self.assertEqual(
            self._names(
                [{"name": "platform", "filter_key": FilterKey.DUPLICATED}], entities=models
            ),
            ["item1", "item2", "item3", "vm1", "vm2"],
        )

    def test_renamed_attribute_of_joined_model(self) -> None:
        rack: Entity = self.create_entity(
            self.user, "rack", attrs=[{"name": "server", "type": AttrType.OBJECT}]
        )
        rack.attrs.get(name="server").referral.add(self.model)
        for name in ("item1", "item3"):
            item = Entry.objects.get(name=name, schema=self.model)
            self.add_entry(self.user, "rack-" + name, rack, values={"server": item.id})
        self._rename(self.model.attrs.get(name="os"), "platform")
        EntityAttr.objects.create(
            name="new", type=AttrType.STRING, parent_entity=self.model, created_user=self.user
        )
        search_result = AdvancedSearchService.search_entries(
            self.user, [str(rack.id)], [AttrHint(name="server")]
        )
        joined = AdvancedSearchService.apply_join_attrs(
            self.user,
            search_result,
            [
                AdvancedSearchJoinAttrInfo.model_validate(
                    {"name": "server", "attrinfo": [{"name": "platform"}, {"name": "new"}]}
                )
            ],
        )
        self.assertEqual(
            [
                (x.attrs["server.platform"]["value"], x.attrs["server.new"]["value"])
                for x in joined.ret_values
            ],
            [("linux", ""), ("windows", "")],
        )
        self.assertEqual(
            self._names(
                [{"name": "server"}],
                entities=[rack.id],
                join_attrs=[
                    {"name": "server", "attrinfo": [{"name": "platform", "keyword": "linux"}]}
                ],
            ),
            ["rack-item1"],
        )

    def test_unreadable_joined_item_is_not_shown_as_blank(self) -> None:
        for name, attr_type in (("one", AttrType.OBJECT), ("many", AttrType.ARRAY_OBJECT)):
            with self.subTest(attr_type=attr_type):
                item: Entry = self.add_entry(self.user, "hidden-" + name, self.model)
                rack: Entity = self.create_entity(
                    self.user, "rack-" + name, attrs=[{"name": "server", "type": attr_type}]
                )
                value = [item.id] if attr_type & AttrType._ARRAY else item.id
                self.add_entry(self.user, "rack", rack, values={"server": value})
                item.is_public = False
                item.default_permission = ACLType.Nothing.id
                item.save()
                item.register_es()

                joined = AdvancedSearchService.apply_join_attrs(
                    self.user,
                    AdvancedSearchService.search_entries(
                        self.user, [str(rack.id)], [AttrHint(name="server")]
                    ),
                    [
                        AdvancedSearchJoinAttrInfo.model_validate(
                            {"name": "server", "attrinfo": [{"name": "os"}]}
                        )
                    ],
                )
                [record] = joined.ret_values
                self.assertNotIn("server.os", record.attrs)

    @patch(
        "entry.tasks.export_search_result_v2.delay",
        Mock(side_effect=tasks.export_search_result_v2),
    )
    def test_export_after_renaming_attribute(self) -> None:
        self._rename(self.model.attrs.get(name="os"), "platform")

        resp = self.client.post(
            "/entry/api/v2/advanced_search_result_export/",
            json.dumps(
                {
                    "entities": [self.model.id],
                    "attrinfo": [{"name": "platform", "keyword": "linux"}],
                    "export_style": "csv",
                }
            ),
            "application/json",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            Job.objects.latest("id").get_cache().splitlines(),
            ["Entity,Name,platform", "server,item1,linux", "server,item2,linux"],
        )

    def test_renamed_attribute_that_is_unreadable_on_an_item(self) -> None:
        item1 = Entry.objects.get(name="item1", schema=self.model)
        attr = item1.attrs.get(schema__name="os")
        attr.is_public = False
        attr.default_permission = ACLType.Nothing.id
        attr.save()
        item1.register_es()
        self._rename(self.model.attrs.get(name="os"), "platform")

        platforms = [x["attrs"]["platform"] for x in self._search([{"name": "platform"}])]
        self.assertEqual([x["is_readable"] for x in platforms], [False, True, True, True])
        self.assertNotIn("linux", json.dumps(platforms[0]))

    @patch(
        "entry.tasks.export_search_result_v2.delay",
        Mock(side_effect=tasks.export_search_result_v2),
    )
    def test_export_attribute_added_after_indexing(self) -> None:
        EntityAttr.objects.create(
            name="new", type=AttrType.STRING, parent_entity=self.model, created_user=self.user
        )
        params = {"entities": [self.model.id], "attrinfo": [{"name": "new"}]}
        for style in ("csv", "yaml"):
            with self.subTest(style=style):
                resp = self.client.post(
                    "/entry/api/v2/advanced_search_result_export/",
                    json.dumps({**params, "export_style": style}),
                    "application/json",
                )
                self.assertEqual(resp.status_code, 200)
                output = Job.objects.latest("id").get_cache()
                for name in ("item1", "item2", "item3", "item4"):
                    self.assertIn(name, output)

    def test_attribute_names_that_differ_only_in_case(self) -> None:
        # "os" is readable on the item but "OS" isn't
        item1 = Entry.objects.get(name="item1", schema=self.model)
        memo = item1.attrs.get(schema__name="memo")
        memo.is_public = False
        memo.default_permission = ACLType.Nothing.id
        memo.save()
        item1.register_es()
        self._rename(self.model.attrs.get(name="memo"), "OS")

        attrs = self._search([{"name": "os"}, {"name": "OS"}])[0]["attrs"]
        self.assertEqual(attrs["os"]["value"], {"as_string": "linux"})
        self.assertFalse(attrs["OS"]["is_readable"])
        self.assertNotIn("windows", json.dumps(attrs))

        # "y" is held once by "OS" of this model and once by "os" of the other one
        other: Entity = self.create_entity(
            self.user, "vm", attrs=[{"name": "os", "type": AttrType.STRING}]
        )
        self.add_entry(self.user, "vm1", other, values={"os": "y"})
        self.assertEqual(
            self._names([{"name": "OS", "filter_key": FilterKey.DUPLICATED}]),
            [],
        )

    def test_documents_without_schema_id(self) -> None:
        """Documents that haven't been re-indexed since the upgrade are searched by name"""
        self._index_without_schema_id(self.model)

        (item3,) = self._search([{"name": "os", "keyword": "windows"}])
        self.assertEqual(item3["entry"]["name"], "item3")
        self.assertEqual(item3["attrs"]["os"]["value"], {"as_string": "windows"})
        self.assertEqual(
            self._names([{"name": "os", "filter_key": FilterKey.DUPLICATED}]), ["item1", "item2"]
        )

        # Documents in both formats are found and sorted together
        Entry.objects.get(name="item2", schema=self.model).register_es()
        self.assertEqual(self._names([{"name": "os", "keyword": "linux"}]), ["item1", "item2"])
        self.assertEqual(
            self._names([{"name": "os"}], sort={"target_attrname": "os", "order": "desc"}),
            ["item3", "item1", "item2", "item4"],
        )

    def test_update_documents_adds_schema_id(self) -> None:
        self._index_without_schema_id(self.model)
        AdvancedSearchService.update_documents(self.model, is_update=True)
        self._rename(self.model.attrs.get(name="os"), "platform")

        self.assertEqual(
            self._names([{"name": "platform", "keyword": "linux"}]), ["item1", "item2"]
        )

    def test_name_based_search_is_unchanged(self) -> None:
        """Callers that don't opt in, such as API v1, keep using the names in the index"""
        self._rename(self.model.attrs.get(name="os"), "platform")

        for name, count in (("os", 2), ("platform", 0)):
            resp = AdvancedSearchService.search_entries(
                self.user, [str(self.model.id)], [AttrHint(name=name, keyword="linux")]
            )
            self.assertEqual(resp.ret_count, count)

    def test_schema_ids_in_hints_are_ignored(self) -> None:
        """Hints may come from a request, which must not choose which attribute a name means"""
        memo = self.model.attrs.get(name="memo")
        hint = AttrHint.model_validate({"name": "os", "schema_ids": [memo.id]})
        for match_attrs_by_schema in (False, True):
            hint.schema_ids = [memo.id]
            resp = AdvancedSearchService.search_entries(
                self.user,
                [str(self.model.id)],
                [hint],
                match_attrs_by_schema=match_attrs_by_schema,
            )
            self.assertEqual(resp.ret_values[0].attrs["os"]["value"], "linux")

    def test_simple_search_returns_current_names(self) -> None:
        item1 = Entry.objects.get(name="item1", schema=self.model)
        self._rename(self.model.attrs.get(name="os"), "platform")
        self.model.name = "machine"
        self.model.save(update_fields=["name"])
        model = {"id": self.model.id, "name": "machine"}

        for with_schema_id in (True, False):
            with self.subTest(with_schema_id=with_schema_id):
                if not with_schema_id:
                    self._index_without_schema_id(self.model)

                resp = self.client.get("/entry/api/v2/search/?query=item1")
                self.assertEqual(resp.status_code, 200)
                self.assertEqual([x["id"] for x in resp.json()], [item1.id])
                self.assertLessEqual(model.items(), resp.json()[0]["schema"].items())

                resp = self.client.get("/entry/api/v2/search/attribute_matches/?query=linux")
                self.assertEqual(resp.status_code, 200)
                results = {x["name"]: x for x in resp.json()["results"]}
                self.assertLessEqual(model.items(), results["item1"]["schema"].items())
                self.assertEqual(
                    results["item1"]["matches"], [{"name": "platform", "value": "linux"}]
                )

    def test_attribute_matches_ignore_values_of_recreated_attribute(self) -> None:
        self.model.attrs.get(name="os").delete()
        attr = EntityAttr.objects.create(
            name="os", type=AttrType.STRING, parent_entity=self.model, created_user=self.user
        )
        for item in Entry.objects.filter(schema=self.model):
            item.add_attribute_from_base(attr, self.user)

        resp = self.client.get("/entry/api/v2/search/attribute_matches/?query=linux")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            {x["name"]: x["matches"] for x in resp.json()["results"]},
            {"item1": [], "item2": [], "item3": [{"name": "memo", "value": "linux"}]},
        )
