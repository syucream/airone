from airone.lib.test import AironeViewTest
from airone.lib.types import AttrType


class EntryReferralACLTest(AironeViewTest):
    def setUp(self):
        super().setUp()

        self.user = self.guest_login()
        self.target_model = self.create_entity(self.user, "target")
        self.target = self.add_entry(self.user, "target", self.target_model)

        attrs = [{"name": "ref", "type": AttrType.OBJECT, "ref": self.target_model}]
        self.public_model = self.create_entity(self.user, "public", attrs=attrs)
        self.private_model = self.create_entity(self.user, "private", attrs=attrs)
        self.public_referrer = self.add_entry(
            self.user, "public-referrer", self.public_model, values={"ref": self.target}
        )
        self.add_entry(
            self.user, "private-referrer", self.private_model, values={"ref": self.target}
        )
        self.private_model.is_public = False
        self.private_model.save()

    def test_referrers_the_user_cannot_read_are_hidden(self):
        resp = self.client.get("/entry/api/v2/%d/referral/" % self.target.id)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual([x["id"] for x in resp.json()["results"]], [self.public_referrer.id])

    def test_unreadable_entry_is_refused(self):
        self.target_model.is_public = False
        self.target_model.save()

        resp = self.client.get("/entry/api/v2/%d/referral/" % self.target.id)
        self.assertEqual(resp.status_code, 403)
