from service.domain import applications
from tests.allotment_sample import AllotmentCase, GARDEN, person


class ApplicationTests(AllotmentCase):
    def test_duplicate_household_does_not_stop_batch(self):
        result = applications.enroll_batch(self.db, [
            person(), person("duplicate", household="house-A"), person("C"),
        ])
        self.assertEqual([x["application"] for x in result["accepted"]], ["A", "C"])
        self.assertEqual(result["rejected"], [{"row": 1, "reason": "household_already_enrolled"}])

    def test_zone_order_persisted_and_same_entry_time_required(self):
        applications.save(self.db, person(zones=["river", "hedge"]))
        edited = applications.save(self.db, person(expected_revision=1, zones=["hedge", "river"]))
        self.assertEqual(edited.zones, ("hedge", "river"))
        self.assertEqual(edited.revision, 2)
        with self.assertRaisesRegex(ValueError, "immutable"):
            applications.save(self.db, person(expected_revision=2, entered=59))

    def test_future_applications_not_available_for_match(self):
        applications.save(self.db, person(entered=123))
        self.assertEqual(applications.waiting(self.db, GARDEN, 122), [])
        self.assertEqual(applications.waiting(self.db, GARDEN, 123)[0].id, "A")

    def test_whitespace_zone_duplicates_rejected(self):
        with self.assertRaises(ValueError):
            applications.save(self.db, person(zones=["river", " river "]))
        self.assertIsNone(applications.get(self.db, "A"))

    def test_withdrawn_household_can_submit_new_application(self):
        applications.save(self.db, person())
        applications.change_state(self.db, "A", "waiting", "withdrawn")
        again = applications.save(self.db, person("B", household="house-A", entered=150))
        self.assertEqual(again.state, "waiting")
        self.assertEqual(applications.get(self.db, "A").state, "withdrawn")

    def test_wait_bands_are_half_open(self):
        self.enroll(person("A", entered=0), person("B", entered=30, accessible=True),
                    person("C", entered=59), person("D", entered=61))
        bands = applications.waitlist_bands(self.db, GARDEN, 60, [60, 30, 30])
        self.assertEqual(bands["bands"], [
            {"start": 0, "end": 30, "waiting": 1, "accessibility_need": 0},
            {"start": 30, "end": 60, "waiting": 1, "accessibility_need": 1},
            {"start": 60, "end": None, "waiting": 1, "accessibility_need": 0},
        ])
