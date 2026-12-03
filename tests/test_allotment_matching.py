from service.domain import applications, matching, plots, policies
from tests.allotment_sample import AllotmentCase, GARDEN, parcel, person


class MatchingTests(AllotmentCase):
    def test_scarce_plot_assignment_leaves_common_plot_available(self):
        special = plots.update(self.db, parcel("special", raised=True))
        common = plots.update(self.db, parcel("common"))
        veteran = applications.save(self.db, person("old", entered=1))
        new = applications.save(self.db, person("new", raised=True))
        policy = policies.current(self.db, GARDEN)
        assignments, _ = matching.choose(policy, [veteran, new], [special, common], 120, 8)
        self.assertEqual([(p.applicant.id, p.plot.id) for p in assignments],
                         [("new", "special"), ("old", "common")])

    def test_one_offer_per_waiter_and_plot(self):
        plots.update(self.db, parcel("first"))
        plots.update(self.db, parcel("second"))
        self.enroll(person())
        released = self.round()
        self.assertEqual(len(released["invitations"]), 1)
        self.assertEqual(len(self.round("next", 121)["invitations"]), 0)

    def test_suppression_has_a_traceable_reason(self):
        self.sample()
        policy, candidates, availability = matching.snapshot(self.db, GARDEN, 120, set(), set())
        chosen, rejected = matching.choose(policy, candidates, availability, 120, 3, {("A", "P1")})
        self.assertEqual(chosen, [])
        self.assertEqual(rejected, {"previously_declined": 1})

    def test_round_delta_replays_historical_matches(self):
        self.sample()
        self.round()
        self.round("r2", 121)
        delta = matching.round_delta(self.db, "r1", "r2")
        self.assertEqual(delta["removed"], [["A", "P1"]])
        self.assertEqual(delta["added"], [])

    def test_round_does_not_allow_temporal_regression(self):
        self.sample()
        self.round()
        with self.assertRaisesRegex(ValueError, "precede"):
            self.round("earlier", 119)
        self.assertEqual([r["round_id"] for r in matching.round_history(self.db, GARDEN, 10)], ["r1"])

    def test_option_preview_lists_excluded_area(self):
        self.enroll(person(minimum_area=30))
        plots.update(self.db, parcel("small", area=20))
        plots.update(self.db, parcel("large", area=35))
        policy, people, open_plots = matching.snapshot(self.db, GARDEN, 120, set(), set())
        preview = matching.preview_candidates(policy, people, open_plots, 120, "A")
        self.assertEqual([r["plot"] for r in preview["options"]], ["large"])
        self.assertEqual(preview["filtered"]["area_below_minimum"], 1)

    def test_preview_and_round_both_exclude_declined_invites(self):
        self.sample()
        proposed = self.round()["invitations"][0]
        self.run_action("respond", invitation=proposed["id"], application="A", now=123, accept=False)
        preview = self.run_action("match-explanation", garden=GARDEN, application="A", now=124)
        self.assertEqual(preview["options"], [])
        self.assertEqual(preview["filtered"], {"previously_declined": 1})
        self.assertEqual(self.round("r2", 125)["filtered"], {"previously_declined": 1})
