import json

from rest_framework import status

from airone.lib.test import AironeViewTest
from common.tests.compat import post_import
from entity.models import Entity
from user.models import User
from webhook.models import Webhook


class ReadonlyUserPermissionTest(AironeViewTest):
    def setUp(self):
        super().setUp()

        self.user: User = self.guest_login()
        self.user.is_readonly = True
        self.user.save()

        self.entity: Entity = self.create_entity(user=self.user, name="test-entity")

    def test_create_entity_is_forbidden_for_readonly_user(self):
        params = {"name": "new-entity", "note": "", "attrs": [], "webhooks": []}
        resp = self.client.post("/entity/api/v2/", json.dumps(params), "application/json")
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_update_entity_is_forbidden_for_readonly_user(self):
        params = {"name": "updated-entity", "note": "", "attrs": [], "webhooks": []}
        resp = self.client.put(
            f"/entity/api/v2/{self.entity.id}/", json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_delete_entity_is_forbidden_for_readonly_user(self):
        resp = self.client.delete(f"/entity/api/v2/{self.entity.id}/")
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_retrieve_entity_is_allowed_for_readonly_user(self):
        resp = self.client.get(f"/entity/api/v2/{self.entity.id}/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

    def test_retrieve_entity_hides_webhooks_from_readonly_user(self):
        # The entity is public, but a read-only user can never edit its webhooks
        webhook = Webhook.objects.create(
            url="https://example.com/",
            headers=[{"header_key": "X-Api-Key", "header_value": "secret-key"}],
        )
        self.entity.webhooks.add(webhook)

        resp = self.client.get(f"/entity/api/v2/{self.entity.id}/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.json()["webhooks"], [])
        self.assertNotIn("secret-key", resp.content.decode())

    def test_create_entry_is_forbidden_for_readonly_user(self):
        params = {"name": "new-entry", "attrs": []}
        resp = self.client.post(
            f"/entity/api/v2/{self.entity.id}/entries/", json.dumps(params), "application/json"
        )
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_import_entity_is_forbidden_for_readonly_user(self):
        resp = post_import(
            self, "/entity/api/v2/import", b"Entity: []", content_type="application/yaml"
        )
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_import_preview_is_forbidden_for_readonly_user(self):
        resp = self.client.post(
            "/entity/api/v2/import/preview",
            b"Entity: []\nEntityAttr: []",
            content_type="application/yaml",
        )
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)
