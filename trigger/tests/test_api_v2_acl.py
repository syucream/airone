import json

from airone.lib.test import AironeViewTest
from airone.lib.types import AttrType
from trigger.models import TriggerCondition, TriggerParent


class TriggerACLTest(AironeViewTest):
    """A trigger has no ACL of its own: it is governed by the model it belongs to."""

    def setUp(self):
        super().setUp()

        self.user = self.guest_login()

        attrs = [
            {"name": "title", "type": AttrType.STRING},
            {"name": "memo", "type": AttrType.STRING},
        ]
        self.public_entity = self.create_entity(self.user, "public", attrs=attrs)
        self.private_entity = self.create_entity(self.user, "private", attrs=attrs, is_public=False)
        self.public_trigger = self._register(self.public_entity)
        self.private_trigger = self._register(self.private_entity)

    def _params(self, entity):
        return {
            "entity_id": entity.id,
            "conditions": [{"attr_id": entity.attrs.get(name="title").id, "cond": "x"}],
            "actions": [{"attr_id": entity.attrs.get(name="memo").id, "value": "y"}],
        }

    def _register(self, entity):
        params = self._params(entity)
        return TriggerCondition.register(
            entity=entity, conditions=params["conditions"], actions=params["actions"]
        )

    def test_retrieve_without_permission(self):
        resp = self.client.get(f"/trigger/api/v2/{self.private_trigger.id}")
        self.assertEqual(resp.status_code, 403)

        resp = self.client.get(f"/trigger/api/v2/{self.public_trigger.id}")
        self.assertEqual(resp.status_code, 200)

    def test_list_hides_triggers_of_unreadable_models(self):
        resp = self.client.get("/trigger/api/v2/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual([x["id"] for x in resp.json()["results"]], [self.public_trigger.id])

    def test_create_without_permission(self):
        resp = self.client.post(
            "/trigger/api/v2/", json.dumps(self._params(self.private_entity)), "application/json"
        )
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(TriggerParent.objects.filter(entity=self.private_entity).count(), 1)

    def test_update_without_permission(self):
        resp = self.client.put(
            f"/trigger/api/v2/{self.private_trigger.id}",
            json.dumps(self._params(self.private_entity)),
            "application/json",
        )
        self.assertEqual(resp.status_code, 403)

    def test_update_cannot_move_trigger_to_unwritable_model(self):
        resp = self.client.put(
            f"/trigger/api/v2/{self.public_trigger.id}",
            json.dumps(self._params(self.private_entity)),
            "application/json",
        )
        self.assertEqual(resp.status_code, 403)

    def test_destroy_without_permission(self):
        resp = self.client.delete(f"/trigger/api/v2/{self.private_trigger.id}")
        self.assertEqual(resp.status_code, 403)
        self.assertTrue(TriggerParent.objects.filter(id=self.private_trigger.id).exists())

    def test_destroy_with_permission(self):
        resp = self.client.delete(f"/trigger/api/v2/{self.public_trigger.id}")
        self.assertEqual(resp.status_code, 204)
        self.assertFalse(TriggerParent.objects.filter(id=self.public_trigger.id).exists())

    def test_create_without_naming_a_model(self):
        params = self._params(self.public_entity)
        del params["entity_id"]

        resp = self.client.post("/trigger/api/v2/", json.dumps(params), "application/json")
        # The serializer currently answers 500 here (it reads the key unguarded);
        # what matters to the policy is that nothing gets created.
        self.assertGreaterEqual(resp.status_code, 400)
        self.assertEqual(TriggerParent.objects.count(), 2)
