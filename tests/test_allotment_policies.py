from service.domain import applications, plots, policies
from tests.allotment_sample import AllotmentCase, GARDEN, parcel, person


class PolicyTests(AllotmentCase):
    def test_exact_accessible_need_takes_priority(self):
        policy = policies.current(self.db, GARDEN)
        original = applications.save(self.db, person(entered=0))
        accessible = applications.save(self.db, person("B", accessible=True))
        candidate = plots.update(self.db, parcel(accessible=True))
        self.assertTrue(policies.reserve_accessible(policy, original, candidate, [accessible], 120))
        self.assertFalse(policies.reserve_accessible(policy, accessible, candidate, [accessible], 120))

    def test_temporary_reserved_window_has_boundary(self):
        policy = policies.current(self.db, GARDEN)
        normal = applications.save(self.db, person())
        candidate = plots.update(self.db, parcel(accessible=True))
        self.assertTrue(policies.reserve_accessible(policy, normal, candidate, [], 119))
        self.assertFalse(policies.reserve_accessible(policy, normal, candidate, [], 120))

    def test_match_reasons_exhaust_hard_requirements(self):
        candidate = plots.update(self.db, parcel(open=False, garden="Other"))
        applicant = applications.save(self.db, person(accessible=True, raised=True, minimum_area=21))
        self.assertEqual(policies.incompatibilities(applicant, candidate),
                         ["plot_closed", "different_garden", "accessible_required", "raised_required", "area_below_minimum"])

    def test_component_weights_and_deterministic_tie(self):
        applicant = applications.save(self.db, person(zones=["river", "hedge"]))
        candidate = plots.update(self.db, parcel())
        policy = policies.publish(self.db, {"garden": GARDEN, "wait_weight": 3, "preference_weight": 4})
        result = policies.score(policy, applicant, candidate, 130)
        self.assertEqual((result["wait_score"], result["preference_score"], result["score"]), (3, 8, 11))
        self.assertEqual(result["tie"], policies.score(policy, applicant, candidate, 300)["tie"])
        self.assertEqual(result["policy_version"], 1)

    def test_policy_previous_revision_cannot_overwrite_current(self):
        policies.publish(self.db, {"garden": GARDEN, "hold_minutes": 45})
        with self.assertRaisesRegex(ValueError, "changed"):
            policies.publish(self.db, {"garden": GARDEN, "hold_minutes": 46})
        self.assertEqual(policies.current(self.db, GARDEN).hold_minutes, 45)

    def test_eligibility_propagates_all_three_versions(self):
        policy = policies.publish(self.db, {"garden": GARDEN})
        applicant = applications.save(self.db, person())
        candidate = plots.update(self.db, parcel())
        eligibility = policies.eligibility(policy, applicant, candidate, [applicant], 120)
        self.assertTrue(eligibility["eligible"])
        self.assertEqual((eligibility["policy_version"], eligibility["profile_revision"],
                          eligibility["plot_generation"]), (1, 1, 1))
