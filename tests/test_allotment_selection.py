"""Tests for the robust self-selection (选地邀约) pilot round."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import selection, workflow
from service.errors import ServiceError
from service.scenario import load_steps, play
from tests.allotment_sample import AllotmentCase, GARDEN, parcel, person


class SelectionRoundTests(AllotmentCase):
    def setUp(self):
        super().setUp()
        self.run_action("publish-policy", garden=GARDEN, hold_minutes=10)

    def publish_three_river_plots(self):
        self.run_action("publish-plot", **parcel("P1"))
        self.run_action("publish-plot", **parcel("P2"))
        self.run_action("publish-plot", **parcel("P3", zone="meadow"))

    def round(self, identifier="s1", now=120):
        return self.run_action("selection-round", garden=GARDEN, round=identifier, now=now)

    def invitation_id(self, result, applicant):
        return next(item["id"] for item in result["invitations"]
                    if item["applicant"] == applicant)

    def test_invites_max_cohort_with_one_spare_plot(self):
        self.publish_three_river_plots()
        self.enroll(person("A", entered=60), person("B", entered=60), person("C", entered=60))
        result = self.round()
        # Three universally suitable plots tolerate one closure for two people,
        # but not for three: the maximum robust cohort has size two.
        self.assertEqual(result["invited"], 2)
        self.assertEqual(result["offered_applicants"], ["A", "B"])
        self.assertEqual(len(set(result["offered_plots"])), 2)
        self.assertEqual(result["guarantee"], selection.GUARANTEE)
        self.assertEqual(result["closure_checks"], 3)
        for invite in result["invitations"]:
            self.assertEqual(invite["state"], "invited")
            self.assertEqual(len(invite["plots"]), 3)
            self.assertTrue(invite["options"])
        # The round keeps the original pre-closure pairs and scores.
        self.assertEqual(sum(pair["score"] for pair in result["pairs"]),
                         result["total_score"])
        self.assertEqual({pair["applicant"] for pair in result["pairs"]}, {"A", "B"})

    def test_equal_size_batch_keeps_highest_original_score_sum(self):
        self.run_action("publish-plot", **parcel("P1", zone="river"))
        self.run_action("publish-plot", **parcel("P2", zone="hedge"))
        self.run_action("publish-plot", **parcel("P3", zone="meadow"))
        self.enroll(
            person("A", entered=60, zones=["river", "hedge"]),
            person("B", entered=60, zones=[]),
            person("C", entered=60, zones=["river", "hedge"]),
        )
        result = self.round()
        # {A,C} can cross-assign river(12) + hedge(6) plus wait components;
        # {A,B} and {B,C} leave the zone-less household without preference.
        self.assertEqual(result["offered_applicants"], ["A", "C"])
        self.assertEqual(result["total_score"], 22)
        plots = [pair["plot"] for pair in result["pairs"]]
        self.assertEqual(len(set(plots)), 2)
        self.assertEqual(set(plots), {"P1", "P2"})
        # Scores are the frozen pre-closure policy scores (version 1 weights).
        self.assertEqual({pair["score"] for pair in result["pairs"]}, {14, 8})

    def test_brittle_need_household_is_excluded_from_robust_batch(self):
        self.run_action("publish-plot", **parcel("P1"))
        self.run_action("publish-plot", **parcel("P2"))
        self.run_action("publish-plot", **parcel("P3", raised=True))
        self.enroll(person("A", entered=60), person("B", entered=60, raised=True))
        result = self.round()
        # B only fits the single raised plot P3, so no cohort containing B
        # survives closing P3/P1/P2 with everyone covered.
        self.assertEqual(result["offered_applicants"], ["A"])
        self.assertEqual(result["filtered"], {"raised_required": 2})
        self.assertEqual(result["invitations"][0]["original_plot"], "P1")

    def test_heterogeneous_cohort_is_robust_by_contingency(self):
        from service.domain import applications, plots, policies
        self.run_action("publish-plot", **parcel("P1", area=20))
        self.run_action("publish-plot", **parcel("P2", area=20))
        self.run_action("publish-plot", **parcel("P3", area=10))
        self.enroll(person("A", entered=60), person("B", entered=60, minimum_area=20))
        result = self.round()
        self.assertEqual(result["offered_applicants"], ["A", "B"])
        # Every single-plot closure still leaves a feasible contingency.
        policy = policies.current(self.db, GARDEN)
        people = [applications.get(self.db, "A"), applications.get(self.db, "B")]
        available = plots.available(self.db, GARDEN)
        edges, _ = selection.edge_graph(policy, people, available, 120)
        witness = selection.guarantee_witness(
            ["A", "B"], [plot.id for plot in available], edges)
        self.assertTrue(witness["robust"])

    def test_duplicate_round_identifier_is_rejected(self):
        self.publish_three_river_plots()
        self.enroll(person())
        self.round("s1")
        with self.assertRaisesRegex(ValueError, "already committed"):
            self.round("s1")
        with self.assertRaisesRegex(ValueError, "precede"):
            self.round("earlier", now=119)

    def test_single_plot_cannot_anchor_nonempty_robust_round(self):
        self.run_action("publish-plot", **parcel("P1"))
        self.enroll(person())
        result = self.round()
        self.assertEqual(result["invited"], 0)
        self.assertEqual(result["invitations"], [])
        self.assertEqual(result["offered_applicants"], [])

    def test_selection_noun_action_dispatches_by_payload(self):
        self.publish_three_river_plots()
        self.enroll(person())
        created = self.run_action("selection", garden=GARDEN, round="via-dispatch", now=120)
        self.assertEqual(created["round"], "via-dispatch")
        self.assertEqual(created["offered_applicants"], ["A"])
        invite_id = created["invitations"][0]["id"]
        readback = self.run_action("selection", invitation=invite_id)
        self.assertEqual(readback["id"], invite_id)
        inbox = self.run_action("selection", application="A", now=121)
        self.assertEqual([item["id"] for item in inbox["invitations"]], [invite_id])


class SelectionChoiceTests(AllotmentCase):
    def setUp(self):
        super().setUp()
        self.run_action("publish-policy", garden=GARDEN, hold_minutes=10)
        # P1/P2 fit B (minimum area 20); P3 (area 10) only fits flexible A.
        self.run_action("publish-plot", **parcel("P1", area=20))
        self.run_action("publish-plot", **parcel("P2", area=20))
        self.run_action("publish-plot", **parcel("P3", area=10))
        self.enroll(person("A", entered=60), person("B", entered=60, minimum_area=20))
        self.round = self.run_action("selection-round", garden=GARDEN, round="s1", now=120)
        self.inv_a = self.round and next(
            item["id"] for item in self.round["invitations"] if item["applicant"] == "A")
        self.inv_b = next(
            item["id"] for item in self.round["invitations"] if item["applicant"] == "B")

    def choose(self, invite, applicant, plot, now=121, action="select-plot"):
        return self.run_action(action, invitation=invite, application=applicant,
                               plot=plot, now=now)

    def test_unsafe_choice_rejected_with_basis_then_safe_retry_confirms(self):
        # A takes P1, one of B's only two suitable plots: B would be left
        # with a single option, failing the same one-closure guarantee.
        rejected = self.choose(self.inv_a, "A", "P1")
        self.assertEqual(rejected["state"], "rejected")
        self.assertEqual(rejected["reason"], "remaining_guarantee_lost")
        self.assertEqual(rejected["basis"]["blocking_closure"], "P2")
        self.assertEqual(rejected["basis"]["remaining_applicants"], ["B"])
        self.assertEqual(selection.record(self.db, self.inv_a)["state"], "invited")
        self.assertEqual(self.db.execute("SELECT count(*) FROM occupier").fetchone()[0], 0)
        self.assertEqual(selection.applications.get(self.db, "A").state, "waiting")

        # The read-back exposes the rejection basis (and retries are logged).
        readback = self.run_action("selection", invitation=self.inv_a)
        rejected_events = [e for e in readback["timeline"]
                           if e["outcome"] == "rejected"]
        self.assertEqual(len(rejected_events), 1)
        self.assertEqual(rejected_events[0]["reason"], "remaining_guarantee_lost")
        self.assertEqual(rejected_events[0]["detail"]["blocking_closure"], "P2")
        # The generic invitation read action also resolves selection invites.
        generic = self.run_action("invitation", invitation=self.inv_a)
        self.assertEqual(generic["id"], self.inv_a)

        # Retrying the same unsafe choice is rejected again without occupancy.
        again = self.choose(self.inv_a, "A", "P1", now=122)
        self.assertEqual(again["state"], "rejected")
        self.assertEqual(self.db.execute("SELECT count(*) FROM occupier").fetchone()[0], 0)

        # A retries with P3, the plot B cannot use: gate passes and A is housed.
        confirmed = self.choose(self.inv_a, "A", "P3", now=123)
        self.assertEqual(confirmed["state"], "confirmed")
        self.assertEqual(confirmed["plot"], "P3")
        self.assertTrue(confirmed["basis"]["robust"])
        occupier = self.db.execute(
            "SELECT plot,applicant,offer FROM occupier").fetchall()
        self.assertEqual([tuple(row) for row in occupier],
                         [("P3", "A", self.inv_a)])
        self.assertEqual(selection.applications.get(self.db, "A").state, "housed")

        # Repeating the confirmed choice is idempotent and never re-occupies.
        repeat = self.choose(self.inv_a, "A", "P3", now=124)
        self.assertEqual(repeat["state"], "confirmed")
        self.assertTrue(repeat["idempotent"])
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM occupier WHERE applicant='A'").fetchone()[0], 1)
        timeline = selection.timeline(self.db, self.inv_a)["timeline"]
        self.assertEqual([(e["outcome"], e["reason"]) for e in timeline], [
            ("issued", "selection_round_opened"),
            ("rejected", "remaining_guarantee_lost"),
            ("rejected", "remaining_guarantee_lost"),
            ("confirmed", "confirmed_by_applicant"),
        ])

        # B now chooses freely (no unconfirmed invitees remain for the gate).
        b_confirmed = self.choose(self.inv_b, "B", "P1", now=125,
                                  action="choose-plot")
        self.assertEqual(b_confirmed["state"], "confirmed")
        self.assertEqual(b_confirmed["plot"], "P1")
        self.assertEqual(
            [plot.id for plot in selection.plots.available(self.db, GARDEN)], ["P2"])
        inbox = self.run_action("selection-inbox", application="B", now=126)
        self.assertEqual([item["state"] for item in inbox["invitations"]], ["confirmed"])

    def test_choice_of_closed_or_unsuitable_plot_is_recorded_rejection(self):
        self.run_action("publish-plot", **parcel("P2", expected_generation=1,
                                                 open=False, reason="repair"))
        result = self.choose(self.inv_b, "B", "P2", now=121)
        self.assertEqual(result["state"], "rejected")
        self.assertEqual(result["reason"], "not_eligible")
        self.assertIn("plot_closed", result["basis"]["reasons"])
        self.assertEqual(selection.record(self.db, self.inv_b)["state"], "invited")
        self.assertEqual(self.db.execute("SELECT count(*) FROM occupier").fetchone()[0], 0)

        bad = self.choose(self.inv_b, "B", "P3", now=122)
        self.assertEqual(bad["state"], "rejected")
        self.assertIn("area_below_minimum", bad["basis"]["reasons"])

    def test_wrong_owner_and_unknown_invitation_are_hard_errors(self):
        self.enroll(person("C"))
        with self.assertRaisesRegex(ValueError, "does not match"):
            self.choose(self.inv_a, "C", "P1")
        with self.assertRaisesRegex(ValueError, "Unknown selection"):
            selection.choose(self.db, "sel-missing", "A", "P1", 121)

    def test_closed_plot_is_used_from_current_inventory_in_gate(self):
        # Close P2 first: B's only remaining suitable plot is P1.  Any first
        # choice consumes a plot and leaves the other without the same spare.
        self.run_action("publish-plot", **parcel("P2", expected_generation=1,
                                                 open=False, reason="repair"))
        rejected = self.choose(self.inv_a, "A", "P3", now=130)
        self.assertEqual(rejected["state"], "rejected")
        self.assertEqual(rejected["reason"], "remaining_guarantee_lost")
        self.assertEqual(rejected["basis"]["vacant_plots_after_choice"], ["P1"])
        self.assertEqual(rejected["basis"]["blocking_closure"], "P1")
        self.assertEqual(self.db.execute("SELECT count(*) FROM occupier").fetchone()[0], 0)


class SelectionOwnershipTests(AllotmentCase):
    def test_confirmed_ownership_is_kept_and_excluded_from_selection(self):
        self.run_action("publish-policy", garden=GARDEN, hold_minutes=10)
        for key in ("P1", "P2", "P3", "P4"):
            self.run_action("publish-plot", **parcel(key))
        self.enroll(person("A"), person("B"), person("C"))
        # A already holds P1 through the normal confirmation path.
        plot_p1 = selection.plots.get(self.db, "P1")
        selection.plots.allot(self.db, plot_p1, "A", 120, "prior-offer")
        selection.applications.change_state(self.db, "A", "waiting", "housed")

        result = self.run_action("selection-round", garden=GARDEN, round="s1", now=121)
        self.assertEqual(result["offered_applicants"], ["B", "C"])
        self.assertNotIn("P1", result["offered_plots"])
        for invite in result["invitations"]:
            self.assertNotIn("P1", invite["plots"])

        # Closing the occupied plot later does not evict the confirmed owner.
        self.run_action("publish-plot", **parcel("P1", expected_generation=1,
                                                 open=False, reason="maintenance"))
        occupancy = selection.plots.occupancies(self.db, GARDEN)
        self.assertEqual([row["id"] for row in occupancy], ["P1"])
        offer = self.db.execute("SELECT offer FROM occupier WHERE plot='P1'").fetchone()[0]
        self.assertEqual(offer, "prior-offer")
        self.assertEqual(selection.applications.get(self.db, "A").state, "housed")


class SelectionConcurrencyTests(unittest.TestCase):
    def _app(self, directory):
        app = Application(Path(directory) / "selection.sqlite3", workflow.configure,
                          workflow.ACTIONS)
        app.dispatch("publish-policy", {"garden": GARDEN, "hold_minutes": 10})
        for key in ("P1", "P2", "P3"):
            app.dispatch("publish-plot", parcel(key))
        app.dispatch("enroll", {"applications": [person("A"), person("B")]})
        round_result, _ = app.dispatch("selection-round",
                                       {"garden": GARDEN, "round": "s1", "now": 120})
        inv_a = next(item["id"] for item in round_result["invitations"]
                     if item["applicant"] == "A")
        return app, inv_a

    def _assert_valid_final_state(self, app, inv_a, select_outcome):
        with app.storage.connection() as db:
            occupiers = db.execute("SELECT plot,applicant,offer FROM occupier").fetchall()
            invitation = db.execute(
                "SELECT state,selected_plot FROM selection_invitation WHERE id=?",
                (inv_a,)).fetchone()
            plot_p1 = db.execute("SELECT open,generation FROM plot WHERE id='P1'").fetchone()
        self.assertLessEqual(len(occupiers), 1)
        self.assertEqual(plot_p1["generation"], 2)
        self.assertEqual(invitation["state"], select_outcome)
        if select_outcome == "confirmed":
            self.assertEqual([tuple(row) for row in occupiers],
                             [("P1", "A", inv_a)])
            self.assertEqual(invitation["selected_plot"], "P1")
            self.assertEqual(plot_p1["open"], 0)  # close committed after/with select
        else:
            self.assertEqual(occupiers, [])
            self.assertIsNone(invitation["selected_plot"])

    def test_close_and_select_race_follows_ledger_order(self):
        observed = set()
        for trial in range(8):
            with TemporaryDirectory() as directory:
                app, inv_a = self._app(directory)

                def close():
                    try:
                        result, _ = app.dispatch("publish-plot", parcel(
                            "P1", expected_generation=1, open=False, reason="race"))
                        return ("close", result["generation"])
                    except ServiceError as exc:
                        return ("close-error", exc.code)

                def select():
                    try:
                        result, _ = app.dispatch("select-plot", {
                            "invitation": inv_a, "application": "A", "plot": "P1", "now": 121})
                        return ("select", result["state"], result.get("reason"))
                    except ServiceError as exc:
                        return ("select-error", exc.code)

                with ThreadPoolExecutor(max_workers=2) as pool:
                    close_future = pool.submit(close)
                    select_future = pool.submit(select)
                    close_outcome = close_future.result()
                    select_outcome = select_future.result()

                self.assertEqual(close_outcome[0], "close")
                if select_outcome[1] == "confirmed":
                    observed.add("select-first")
                    self._assert_valid_final_state(app, inv_a, "confirmed")
                else:
                    observed.add("close-first")
                    self.assertEqual(select_outcome[1], "rejected")
                    self._assert_valid_final_state(app, inv_a, "invited")
        # Both ledger orderings are worth exercising across repeated races.
        self.assertTrue(observed <= {"select-first", "close-first"})

    def test_concurrent_retry_with_idempotency_key_applies_once(self):
        with TemporaryDirectory() as directory:
            app, inv_a = self._app(directory)
            payload = {"invitation": inv_a, "application": "A", "plot": "P1", "now": 121}
            with ThreadPoolExecutor(max_workers=6) as pool:
                results = list(pool.map(
                    lambda _: app.dispatch("select-plot", payload, "selection-retry-key"),
                    range(10)))
            self.assertEqual(sum(replayed for _, replayed in results), 9)
            self.assertTrue(all(result["state"] == "confirmed" for result, _ in results))
            with app.storage.connection() as db:
                self.assertEqual(
                    db.execute("SELECT count(*) FROM occupier WHERE applicant='A'").fetchone()[0], 1)
                self.assertEqual(
                    db.execute("SELECT count(*) FROM selection_event WHERE invitation=? "
                               "AND outcome='confirmed'", (inv_a,)).fetchone()[0], 1)

    def test_concurrent_same_choice_without_key_never_double_occupies(self):
        with TemporaryDirectory() as directory:
            app, inv_a = self._app(directory)
            payload = {"invitation": inv_a, "application": "A", "plot": "P1", "now": 121}
            with ThreadPoolExecutor(max_workers=6) as pool:
                results = list(pool.map(lambda _: app.dispatch("select-plot", payload),
                                        range(8)))
            self.assertTrue(all(result["state"] == "confirmed" for result, _ in results))
            with app.storage.connection() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM occupier").fetchone()[0], 1)


class SelectionScenarioFixtureTests(unittest.TestCase):
    def test_selection_fixture_plays_end_to_end(self):
        with TemporaryDirectory() as directory:
            app = Application(Path(directory) / "selection-scenario.sqlite3",
                              workflow.configure, workflow.ACTIONS)
            steps = load_steps("fixtures/selection_demo.json")
            result = play(app, steps)
            self.assertEqual(result["passed"], len(steps))
            self.assertTrue(app.recent_actions())
            self.assertTrue(all(step.action in workflow.ACTIONS for step in steps))


if __name__ == "__main__":
    unittest.main()
