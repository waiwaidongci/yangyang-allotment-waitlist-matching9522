from service.domain import invitations
from tests.allotment_sample import AllotmentCase, parcel, person


class InvitationTests(AllotmentCase):
    def setUp(self):
        super().setUp()
        self.sample()
        self.offer = self.round()["invitations"][0]["id"]

    def reply(self, now, yes=True):
        return invitations.respond(self.db, self.offer, "A", now, yes)

    def test_exact_expiry_returns_plot_and_preserves_waitlist(self):
        result = self.reply(130)
        self.assertEqual(result["state"], "expired")
        self.assertEqual(self.run_action("application", application="A")["state"], "waiting")
        second = self.round("r2", 130)
        self.assertEqual(second["offered_plots"], ["P1"])

    def test_acceptance_is_idempotent_at_domain_level(self):
        result = self.reply(125)
        self.assertEqual(result["state"], "accepted")
        self.assertEqual(self.reply(127), result)
        self.assertEqual(len(invitations.timeline(self.db, self.offer)["timeline"]), 2)

    def test_wrong_owner_cannot_confirm_invitation(self):
        self.enroll(person("B"))
        with self.assertRaises(ValueError):
            invitations.respond(self.db, self.offer, "B", 125, True)
        self.assertEqual(invitations.record(self.db, self.offer)["state"], "pending")

    def test_plot_generation_shift_invalidates_unexpired_offer(self):
        self.run_action("publish-plot", **parcel(expected_generation=1, area=21))
        result = self.reply(122)
        self.assertEqual(result["state"], "invalidated")
        self.assertEqual(self.round("r2", 122)["invitations"][0]["plot_generation"], 2)

    def test_decline_ignores_old_pair_until_waiter_revises_profile(self):
        self.assertEqual(self.reply(122, False)["state"], "declined")
        self.assertEqual(self.round("r2", 123)["invitations"], [])
        self.enroll(person(expected_revision=1, zones=["river"]))
        second = self.round("r3", 124)
        self.assertEqual(second["invitations"][0]["application_revision"], 2)

    def test_inbox_and_expiry_worker_share_clock_boundary(self):
        before = invitations.applicant_inbox(self.db, "A", 129)["offers"][0]
        pending = invitations.applicant_inbox(self.db, "A", 130)["offers"][0]
        self.assertEqual(before["minutes_to_expiry"], 1)
        self.assertEqual(pending["state"], "awaiting_expiry")
        invitations.release_expired(self.db, 130)
        observed = invitations.applicant_inbox(self.db, "A", 130)["offers"][0]
        self.assertEqual(observed["state"], "expired")
