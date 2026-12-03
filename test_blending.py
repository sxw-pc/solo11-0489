"""Regression tests for one-level product blending and blend-assessment credentials.

Runs fully offline with the standard library: ``python3 -B -m unittest -v``.
The scenarios follow the station rules: two ordinary treatment batches feed one
blend batch with a fixed recipe; lab blend reports carry jointly possible rows
and support either a correlated (joint) or independent-bounds credential; a
direct container analysis, once registered, always takes over.
"""

from fractions import Fraction
import unittest

from stormwater import FacilityLedger
from rainworks import StormwaterWorks, OperationRejected


class BlendingTests(unittest.TestCase):
    def setUp(self):
        self.raw = FacilityLedger({"north": 400}, period_seconds=100,
                                  discharge_limit=30, sample_max_age_seconds=50)
        self.raw.inflow("north", 400, at=0)
        self.works = StormwaterWorks(self.raw, quality_max_age_seconds=100)
        self.works.register_train("line", 200, 5000, at=0)
        self.clock = 1

    def make_batch(self, batch_id, liters=50):
        w, t = self.works, self.clock
        job = "job-" + batch_id
        w.begin_treatment(job, "line", "north", liters, at=t)
        w.finish_treatment(job, batch_id, liters, at=t + 1)
        w.record_quality("sample-" + batch_id, batch_id, 3, 5, at=t + 2)
        self.clock = t + 3
        return batch_id

    def assert_blocked(self, reason, operation, *args, **kwargs):
        before = self.works.history()
        balance = self.works.water_balance()
        with self.assertRaises(OperationRejected) as caught:
            operation(*args, **kwargs)
        self.assertIn(reason, caught.exception.reasons)
        self.assertEqual(before, self.works.history())
        self.assertEqual(balance, self.works.water_balance())

    def report_rows(self, bacteria_a, bacteria_b, *, turbidity=3):
        return tuple({"A": (turbidity, a), "B": (turbidity, b)}
                     for a, b in zip(bacteria_a, bacteria_b))

    # ------------------------------------------------------------------ structure

    def test_blend_pumps_only_uncommitted_water_and_keeps_station_totals_constant(self):
        w = self.works
        self.make_batch("A")
        self.make_batch("B")
        w.request_water("demand-a", "cust-a", "process", 15, 900, at=self.clock)
        w.allocate_water("alloc-a", "demand-a", "A", 15, at=self.clock)
        self.clock += 1

        w.blend_water("mix", "A", 20, "B", 20, at=self.clock)
        self.assertEqual(w.product("A", at=self.clock)["available_liters"], 15)
        self.assertEqual(w.product("B", at=self.clock)["available_liters"], 30)
        self.assertEqual(w.product("mix", at=self.clock)["available_liters"], 40)
        # Source production, prior commitments and history stay queryable.
        self.assertEqual(w.product("A", at=self.clock)["batch"].liters, 50)
        self.assertEqual(w.demand("demand-a", at=self.clock)["reserved"], 15)
        blend = w.blend("mix")
        self.assertEqual(blend.sources, (("A", 20), ("B", 20)))
        self.assertEqual(blend.liters, 40)
        self.assertEqual(w.product("mix", at=self.clock)["batch"].kind, "blend")
        balance = w.water_balance()
        self.assertEqual(balance["product_storage"], 100)
        self.assertEqual(balance["difference"], 0)

    def test_rejected_blend_is_atomic_and_never_creates_the_new_batch(self):
        w = self.works
        self.make_batch("A")
        self.make_batch("B")
        w.request_water("demand-a", "cust-a", "process", 15, 900, at=self.clock)
        w.allocate_water("alloc-a", "demand-a", "A", 15, at=self.clock)
        self.clock += 1
        w.blend_water("mix", "A", 20, "B", 20, at=self.clock)
        self.clock += 1

        self.assert_blocked("uncommitted_volume_exceeded",
                            w.blend_water, "mix-2", "A", 16, "B", 1, at=self.clock)
        # B's balance must not have moved and the new batch id must not exist.
        self.assertEqual(w.product("B", at=self.clock)["available_liters"], 30)
        with self.assertRaises(KeyError):
            w.blend("mix-2")
        with self.assertRaises(KeyError):
            self.works.product("mix-2", at=self.clock)

    def test_original_commitment_still_ships_on_the_sources_own_analysis(self):
        w = self.works
        self.make_batch("A")
        self.make_batch("B")
        w.request_water("demand-a", "cust-a", "process", 15, 900, at=self.clock)
        w.allocate_water("alloc-a", "demand-a", "A", 15, at=self.clock)
        self.clock += 1
        w.blend_water("mix", "A", 20, "B", 20, at=self.clock)
        self.clock += 1
        w.ship_water("ship-a", "alloc-a", 15, at=self.clock)
        shipment = w.shipment("ship-a")
        self.assertEqual(shipment.sample_id, "sample-A")
        self.assertEqual(shipment.basis, "direct")
        # A physically retains 50 - 20 pumped - 15 shipped = 15 uncommitted liters.
        self.assertEqual(w.product("A", at=self.clock)["available_liters"], 15)
        self.assertEqual(w.water_balance()["difference"], 0)

    def test_batch_id_collision_rejects_before_any_water_moves(self):
        w = self.works
        self.make_batch("A")
        self.make_batch("B")
        w.blend_water("mix", "A", 20, "B", 20, at=self.clock)
        self.clock += 1
        self.assert_blocked("batch_exists",
                            w.blend_water, "mix", "A", 5, "B", 5, at=self.clock)
        # Source balances are untouched after the collision.
        self.assertEqual(w.product("A", at=self.clock)["available_liters"], 30)
        self.assertEqual(w.product("B", at=self.clock)["available_liters"], 30)
        self.assertEqual(w.blend("mix").sources, (("A", 20), ("B", 20)))

    def test_only_one_blending_level_and_held_or_invalid_sources_are_refused(self):
        w = self.works
        self.make_batch("A")
        self.make_batch("B")
        w.blend_water("mix", "A", 20, "B", 20, at=self.clock)
        self.clock += 1
        self.assert_blocked("blend_source_must_be_treatment_batch",
                            w.blend_water, "nested", "mix", 5, "A", 5, at=self.clock)
        self.assert_blocked("blend_sources_must_differ",
                            w.blend_water, "same", "A", 5, "A", 5, at=self.clock)
        w.hold_product("B", "vessel seal", at=self.clock)
        self.assert_blocked("product_held",
                            w.blend_water, "held", "A", 5, "B", 5, at=self.clock)
        with self.assertRaises(ValueError):
            w.blend_water("zero", "A", 0, "B", 5, at=self.clock)
        # Nothing was created by the failed attempts.
        self.assertEqual(set(w.product("mix", at=self.clock)["blend"].source_ids), {"A", "B"})
        with self.assertRaises(KeyError):
            w.blend("nested")

    # ---------------------------------------------------------------- credentials

    def test_joint_credential_keeps_row_correlation_and_bounds_credential_drops_it(self):
        w = self.works
        self.make_batch("A")
        self.make_batch("B")
        w.blend_water("mix", "A", 20, "B", 20, at=self.clock)
        self.clock += 1
        # Bacteria rows (A,B): (4,14) and (14,4); turbidity 3 on every reading.
        w.register_blend_report("report-1", "mix", sampled_at=self.clock,
                                rows=self.report_rows((4, 14), (14, 4)), at=self.clock)
        self.clock += 1

        joint = w.blend_credential("mix", "process", at=self.clock, basis="joint")
        self.assertEqual(joint.report_id, "report-1")
        self.assertEqual(joint.limits, (Fraction(3), Fraction(9)))
        self.assertTrue(joint.weighted)

        # The independent-bounds route can only prove bacteria <= 14.
        bounds = w.blend_credential("mix", "irrigation", at=self.clock, basis="bounds")
        self.assertEqual(bounds.limits, (Fraction(3), Fraction(14)))
        self.assert_blocked("quality_not_suitable",
                            w.blend_credential, "mix", "process", at=self.clock, basis="bounds")

    def test_weighting_uses_exact_fractions_against_integer_limits(self):
        w = self.works
        self.make_batch("A")
        self.make_batch("B")
        w.blend_water("mix", "A", 10, "B", 20, at=self.clock)
        self.clock += 1
        # 10 liters of A at bacteria 1, 20 liters of B at 0 -> 10/3, not a float.
        rows = ({"A": (0, 1), "B": (0, 0)},)
        w.register_blend_report("report", "mix", sampled_at=self.clock, rows=rows, at=self.clock)
        credential = w.blend_credential("mix", "process", at=self.clock, basis="joint")
        self.assertEqual(credential.limits[1], Fraction(1, 3))
        # Just over the process bacteria limit (31/3 > 10) must fail on exact math.
        w.register_blend_report("report-hot", "mix", sampled_at=self.clock,
                                rows=({"A": (0, 31), "B": (0, 0)},), at=self.clock)
        self.assert_blocked("quality_not_suitable",
                            w.blend_credential, "mix", "process",
                            at=self.clock, basis="joint")

    def test_rows_are_possible_states_never_a_synthesized_container_analysis(self):
        w = self.works
        self.make_batch("A")
        self.make_batch("B")
        w.blend_water("mix", "A", 20, "B", 20, at=self.clock)
        self.clock += 1
        w.register_blend_report("report-1", "mix", sampled_at=self.clock,
                                rows=self.report_rows((4, 14), (14, 4)), at=self.clock)
        # No direct container analysis exists merely because a report was filed.
        self.assertIsNone(w.product("mix", at=self.clock)["latest_sample"])
        report = w.blend_report("report-1")
        self.assertEqual(len(report.rows), 2)
        for row in report.rows:
            self.assertEqual({item[0] for item in row}, {"A", "B"})
            self.assertTrue(all(type(item[index]) is int
                                for item in row for index in (1, 2)))
        # Malformed rows never reach the book.
        for bad in ((), ({"A": (1, 1)},), ({"A": (1, 1), "B": (-1, 2)},)):
            with self.assertRaises((OperationRejected, ValueError)):
                w.register_blend_report("bad-" + str(len(bad)), "mix",
                                        sampled_at=self.clock, rows=bad, at=self.clock)
        with self.assertRaises(OperationRejected) as caught:
            w.register_blend_report("not-weighted", "mix", sampled_at=self.clock,
                                    rows=({"A": (1, 1), "B": (1, 1)},),
                                    at=self.clock, weighted=False)
        self.assertIn("weighted_blending_not_confirmed", caught.exception.reasons)

    # ------------------------------------------------------- withdrawal lifecycle

    def test_report_withdrawal_keeps_old_tickets_but_blocks_new_releases(self):
        w = self.works
        self.make_batch("A")
        self.make_batch("B")
        w.blend_water("mix", "A", 20, "B", 20, at=self.clock)
        self.clock += 1
        w.register_blend_report("report-1", "mix", sampled_at=self.clock,
                                rows=self.report_rows((4, 14), (14, 4)), at=self.clock)
        self.clock += 1
        w.request_water("demand-mix", "cust-mix", "irrigation", 15, 900, at=self.clock)
        w.allocate_water("alloc-mix", "demand-mix", "mix", 15,
                         at=self.clock, basis="joint")
        self.clock += 1
        w.ship_water("ship-1", "alloc-mix", 10, at=self.clock, basis="joint")
        self.assertEqual(w.shipment("ship-1").sample_id, "report-1")
        self.assertEqual(w.shipment("ship-1").basis, "joint")
        self.clock += 1

        w.withdraw_blend_report("report-1", at=self.clock)
        self.assert_blocked("blend_report_required",
                            w.ship_water, "ship-2", "alloc-mix", 5, at=self.clock)
        # The old ticket still shows the delivered 10 liters and its report basis.
        self.assertEqual(w.shipment("ship-1").liters, 10)
        self.assertEqual(w.shipment("ship-1").sample_id, "report-1")
        # The undelivered 5 liters remain reserved for the same customer.
        status = w.demand("demand-mix", at=self.clock)
        self.assertEqual((status["delivered"], status["reserved"], status["uncovered"]),
                         (10, 5, 0))
        self.assert_blocked("report_already_withdrawn",
                            w.withdraw_blend_report, "report-1", at=self.clock)

    def test_direct_container_analysis_releases_the_remainder_under_its_own_basis(self):
        w = self.works
        self.make_batch("A")
        self.make_batch("B")
        w.blend_water("mix", "A", 20, "B", 20, at=self.clock)
        self.clock += 1
        w.register_blend_report("report-1", "mix", sampled_at=self.clock,
                                rows=self.report_rows((4, 14), (14, 4)), at=self.clock)
        self.clock += 1
        w.request_water("demand-mix", "cust-mix", "irrigation", 15, 900, at=self.clock)
        w.allocate_water("alloc-mix", "demand-mix", "mix", 15,
                         at=self.clock, basis="joint")
        self.clock += 1
        w.ship_water("ship-1", "alloc-mix", 10, at=self.clock, basis="joint")
        self.clock += 1
        w.withdraw_blend_report("report-1", at=self.clock)
        self.clock += 1
        w.record_quality("container-sample", "mix", 3, 4, at=self.clock)
        w.ship_water("ship-2", "alloc-mix", 5, at=self.clock)

        first, second = w.shipment("ship-1"), w.shipment("ship-2")
        self.assertEqual((first.sample_id, first.basis), ("report-1", "joint"))
        self.assertEqual((second.sample_id, second.basis), ("container-sample", "direct"))
        # Once direct evidence exists, a report credential can never be used again.
        self.assert_blocked("direct_analysis_governs",
                            w.ship_water, "ship-3", "alloc-mix", 1,
                            at=self.clock, basis="joint")
        self.assertEqual(w.demand("demand-mix", at=self.clock)["reserved"], 0)
        balance = w.water_balance()
        self.assertEqual(balance["customer_custody"], 15)
        self.assertEqual(balance["difference"], 0)

    def test_same_second_withdrawal_and_shipment_follow_registration_order(self):
        w = self.works
        self.make_batch("A")
        self.make_batch("B")
        w.blend_water("mix", "A", 20, "B", 20, at=self.clock)
        self.clock += 1
        w.register_blend_report("report-1", "mix", sampled_at=self.clock,
                                rows=({"A": (1, 2), "B": (1, 2)},), at=self.clock)
        w.request_water("demand-mix", "cust-mix", "irrigation", 8, 900, at=self.clock)
        w.allocate_water("alloc-mix", "demand-mix", "mix", 8,
                         at=self.clock, basis="joint")
        moment = self.clock + 5
        # Withdrawal registered first in the same second: the release is refused.
        w.withdraw_blend_report("report-1", at=moment)
        self.assert_blocked("blend_report_required",
                            w.ship_water, "late-1", "alloc-mix", 4, at=moment)
        # A replacement report registered before a later same-second release works.
        w.register_blend_report("report-2", "mix", sampled_at=moment,
                                rows=({"A": (1, 2), "B": (1, 2)},), at=moment)
        w.ship_water("late-1", "alloc-mix", 4, at=moment, basis="joint")
        self.assertEqual(w.shipment("late-1").sample_id, "report-2")

    # ------------------------------------------------------------ age and governs

    def test_report_age_runs_from_sampling_and_pumping_or_orders_do_not_renew_it(self):
        self.raw = FacilityLedger({"north": 400}, period_seconds=100,
                                  discharge_limit=30, sample_max_age_seconds=50)
        self.raw.inflow("north", 400, at=0)
        self.works = StormwaterWorks(self.raw, quality_max_age_seconds=10)
        self.works.register_train("line", 200, 5000, at=0)
        self.clock = 1
        w = self.works
        self.make_batch("A")
        self.make_batch("B")
        sampled_at = self.clock
        w.blend_water("mix", "A", 20, "B", 20, at=sampled_at)
        w.register_blend_report("report-1", "mix", sampled_at=sampled_at,
                                rows=({"A": (1, 2), "B": (1, 2)},), at=sampled_at)
        # Exactly at the age limit the report still works.
        w.blend_credential("mix", "irrigation", at=sampled_at + 10, basis="joint")
        w.request_water("demand-mix", "cust-mix", "irrigation", 5, 900,
                        at=sampled_at + 10)
        w.allocate_water("alloc-mix", "demand-mix", "mix", 5,
                         at=sampled_at + 10, basis="joint")
        # One second past the limit, pumping/order history cannot extend it.
        self.assert_blocked("blend_report_expired",
                            w.ship_water, "late", "alloc-mix", 5,
                            at=sampled_at + 11, basis="joint")

    def test_direct_analysis_governs_even_when_the_report_would_still_pass(self):
        w = self.works
        self.make_batch("A")
        self.make_batch("B")
        w.blend_water("mix", "A", 20, "B", 20, at=self.clock)
        self.clock += 1
        w.register_blend_report("report-1", "mix", sampled_at=self.clock,
                                rows=({"A": (1, 1), "B": (1, 1)},), at=self.clock)
        self.clock += 1
        w.record_quality("container-sample", "mix", 3, 4, at=self.clock)
        w.request_water("demand-mix", "cust-mix", "irrigation", 5, 900, at=self.clock)
        self.assert_blocked("direct_analysis_governs",
                            w.allocate_water, "alloc-report", "demand-mix", "mix", 5,
                            at=self.clock, basis="joint")
        w.allocate_water("alloc-direct", "demand-mix", "mix", 5, at=self.clock)
        # A failing direct analysis holds the product and the report cannot bypass it.
        w.record_quality("container-failed", "mix", 25, 110, at=self.clock + 1)
        self.assertTrue(w.product("mix", at=self.clock + 1)["held"])
        self.assert_blocked("product_held",
                            w.ship_water, "blocked", "alloc-direct", 1,
                            at=self.clock + 1, basis="bounds")

    def test_aged_out_direct_analysis_is_not_rescued_by_a_fresh_report(self):
        self.raw = FacilityLedger({"north": 400}, period_seconds=100,
                                  discharge_limit=30, sample_max_age_seconds=50)
        self.raw.inflow("north", 400, at=0)
        self.works = StormwaterWorks(self.raw, quality_max_age_seconds=5)
        self.works.register_train("line", 200, 5000, at=0)
        self.clock = 1
        w = self.works
        self.make_batch("A")
        self.make_batch("B")
        direct_at = self.clock
        w.blend_water("mix", "A", 20, "B", 20, at=direct_at)
        w.record_quality("container-sample", "mix", 1, 1, at=direct_at)
        w.register_blend_report("fresh-report", "mix", sampled_at=direct_at + 4,
                                rows=({"A": (1, 1), "B": (1, 1)},), at=direct_at + 4)
        w.request_water("demand-mix", "cust-mix", "irrigation", 5, 900, at=direct_at + 10)
        self.assert_blocked("product_sample_expired",
                            w.allocate_water, "alloc-mix", "demand-mix", "mix", 5,
                            at=direct_at + 10)
        self.assert_blocked("direct_analysis_governs",
                            w.allocate_water, "alloc-mix-2", "demand-mix", "mix", 5,
                            at=direct_at + 10, basis="joint")

    # ------------------------------------------------------------- full shift view

    def test_full_blend_shift_conserves_water_and_keeps_every_basis_queryable(self):
        w = self.works
        self.make_batch("A")
        self.make_batch("B")
        # A keeps a separate 15-liter process commitment outside the blend.
        w.request_water("demand-a", "cust-a", "process", 15, 900, at=self.clock)
        w.allocate_water("alloc-a", "demand-a", "A", 15, at=self.clock)
        self.clock += 1
        w.blend_water("mix", "A", 20, "B", 20, at=self.clock)
        self.clock += 1
        w.register_blend_report("report-1", "mix", sampled_at=self.clock,
                                rows=self.report_rows((4, 14), (14, 4)), at=self.clock)
        self.clock += 1
        w.request_water("demand-mix", "cust-mix", "irrigation", 15, 900, at=self.clock)
        w.allocate_water("alloc-mix", "demand-mix", "mix", 15,
                         at=self.clock, basis="joint")
        self.clock += 1
        w.ship_water("ship-a", "alloc-a", 15, at=self.clock)
        w.ship_water("ship-mix-1", "alloc-mix", 10, at=self.clock, basis="joint")
        self.clock += 1
        w.withdraw_blend_report("report-1", at=self.clock)
        self.assert_blocked("blend_report_required",
                            w.ship_water, "ship-mix-2", "alloc-mix", 5, at=self.clock)
        self.clock += 1
        w.record_quality("container-sample", "mix", 3, 4, at=self.clock)
        w.ship_water("ship-mix-2", "alloc-mix", 5, at=self.clock)

        # Each ticket points at the evidence actually used for that release.
        self.assertEqual((w.shipment("ship-a").sample_id, w.shipment("ship-a").basis),
                         ("sample-A", "direct"))
        self.assertEqual((w.shipment("ship-mix-1").sample_id,
                          w.shipment("ship-mix-1").basis), ("report-1", "joint"))
        self.assertEqual((w.shipment("ship-mix-2").sample_id,
                          w.shipment("ship-mix-2").basis),
                         ("container-sample", "direct"))
        # Customer on-hand water, station product stock and the station difference.
        balance = w.water_balance()
        self.assertEqual(balance["customer_custody"], 30)
        self.assertEqual(balance["product_storage"], 70)
        self.assertEqual(balance["difference"], 0)
        self.assertEqual(w.demand("demand-mix", at=self.clock)["reserved"], 0)
        self.assertEqual(w.demand("demand-a", at=self.clock)["reserved"], 0)
        kinds = [action.kind for action in w.history()]
        self.assertIn("blend_water", kinds)
        self.assertIn("register_blend_report", kinds)
        self.assertIn("withdraw_blend_report", kinds)


if __name__ == "__main__":
    unittest.main()
