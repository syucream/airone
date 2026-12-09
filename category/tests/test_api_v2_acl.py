import json

from airone.lib.test import AironeViewTest
from entity.models import Entity


class CategoryReferencedModelACLTest(AironeViewTest):
    """Attaching a model to a category edits that model, so it needs Writable on it."""

    def setUp(self):
        super().setUp()

        self.user = self.guest_login()
        self.public_model = self.create_entity(self.user, "public")
        self.private_model = self.create_entity(self.user, "private", is_public=False)

    def _params(self, models: list[Entity]) -> str:
        return json.dumps(
            {
                "name": "category",
                "note": "",
                "priority": 0,
                "models": [{"id": x.id, "name": x.name} for x in models],
            }
        )

    def test_create_with_unwritable_model(self):
        resp = self.client.post(
            "/category/api/v2/", self._params([self.private_model]), "application/json"
        )
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.private_model.categories.count(), 0)

    def test_update_with_unwritable_model(self):
        category = self.create_category(self.user, "category", models=[self.public_model])

        resp = self.client.put(
            "/category/api/v2/%d/" % category.id,
            self._params([self.public_model, self.private_model]),
            "application/json",
        )
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.private_model.categories.count(), 0)

    def test_create_and_update_with_writable_model(self):
        resp = self.client.post(
            "/category/api/v2/", self._params([self.public_model]), "application/json"
        )
        self.assertEqual(resp.status_code, 201)

        resp = self.client.put(
            "/category/api/v2/%d/" % resp.json()["id"],
            self._params([self.public_model]),
            "application/json",
        )
        self.assertEqual(resp.status_code, 200)

    def test_create_with_unwritable_model_sent_as_form(self):
        # A nested list arrives as "models[0]id" keys, with no "models" key at all.
        resp = self.client.post(
            "/category/api/v2/",
            {
                "name": "category",
                "priority": 0,
                "models[0]id": self.private_model.id,
                "models[0]name": self.private_model.name,
            },
        )
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.private_model.categories.count(), 0)
