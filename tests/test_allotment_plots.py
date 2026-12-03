from service.domain import plots
from tests.allotment_sample import AllotmentCase, GARDEN, parcel


class InventoryTests(AllotmentCase):
    def test_publish_update_protects_generation(self):
        first = plots.update(self.db, parcel())
        second = plots.update(self.db, parcel(expected_generation=1, area=21))
        self.assertEqual((first.generation, second.generation), (1, 2))
        with self.assertRaisesRegex(ValueError, "changed"):
            plots.update(self.db, parcel(expected_generation=1))
        self.assertEqual(plots.get(self.db, "P1").area, 21)

    def test_closed_rows_excluded_from_available(self):
        plots.update(self.db, parcel(open=False))
        plots.update(self.db, parcel("P2"))
        self.assertEqual([row.id for row in plots.available(self.db)], ["P2"])

    def test_moving_plot_to_other_garden_is_rejected(self):
        plots.update(self.db, parcel())
        with self.assertRaisesRegex(ValueError, "move"):
            plots.update(self.db, parcel(expected_generation=1, garden="Orchard"))
        self.assertEqual(plots.get(self.db, "P1").garden, GARDEN)

    def test_occupancy_excludes_plot_until_matching_release(self):
        row = plots.update(self.db, parcel())
        plots.allot(self.db, row, "A", 125, "first")
        self.assertEqual(plots.available(self.db), [])
        with self.assertRaises(ValueError):
            plots.release(self.db, "P1", "old")
        self.assertEqual(plots.occupancies(self.db, GARDEN)[0]["accepted_at"], 125)
        plots.release(self.db, "P1", "first")
        self.assertEqual(plots.available(self.db)[0].id, "P1")

    def test_change_report_filters_history_by_generation(self):
        plots.update(self.db, parcel())
        plots.update(self.db, parcel(expected_generation=1, open=False, reason="repair"))
        report = plots.changes(self.db, "P1", 1)
        self.assertEqual(report["current_generation"], 2)
        self.assertEqual(report["changes"], [{"generation": 2, "state": "closed", "reason": "repair"}])

    def test_occupancy_statistics_counts_zone_capacity(self):
        first = plots.update(self.db, parcel("A"))
        plots.update(self.db, parcel("B", area=10))
        plots.update(self.db, parcel("C", zone="hedge", open=False))
        plots.allot(self.db, first, "A", 123, "offer")
        result = plots.utilization(self.db, GARDEN)
        self.assertEqual(result["zones"], [
            {"zone": "hedge", "total": 1, "open": 0, "occupied": 0, "surface": 20},
            {"zone": "river", "total": 2, "open": 2, "occupied": 1, "surface": 30},
        ])
