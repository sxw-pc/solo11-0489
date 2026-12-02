from concurrent.futures import ThreadPoolExecutor
import unittest

from stormwater import FacilityLedger
from rainworks import StormwaterWorks, OperationRejected
from rainworks.demo import demonstration


class RainworksTests(unittest.TestCase):
    def setUp(self):
        self.raw = FacilityLedger({"north": 200, "south": 80}, period_seconds=100,
            discharge_limit=30, sample_max_age_seconds=20)
        self.raw.inflow("north", 200, at=0)
        self.works = StormwaterWorks(self.raw, quality_max_age_seconds=10)
        self.works.register_train("A", 100, 150, at=0)

    def produce(self, amount=80, output=70):
        w = self.works
        w.begin_treatment("job", "A", "north", amount, at=1)
        w.finish_treatment("job", "product", output, at=2)
        w.record_quality("s1", "product", 2, 3, at=3)

    def delivery(self, amount=40):
        self.produce()
        w = self.works
        w.request_water("d", "parks", "irrigation", 60, 20, at=4)
        w.allocate_water("a", "d", "product", 60, at=5)
        w.ship_water("ship", "a", amount, at=6)

    def assert_blocked(self, reason, operation, *args, **kwargs):
        before = self.works.history()
        balance = self.works.water_balance()
        with self.assertRaises(OperationRejected) as caught:
            operation(*args, **kwargs)
        self.assertIn(reason, caught.exception.reasons)
        self.assertEqual(before, self.works.history())
        self.assertEqual(balance, self.works.water_balance())

    def test_processing_is_internal_water_movement_and_requires_product_evidence(self):
        w = self.works
        w.begin_treatment("job", "A", "north", 80, at=1)
        self.assertEqual(self.raw.volume("north"), 120)
        self.assertEqual(self.raw.period_totals(1).controlled, 0)
        self.assertEqual(w.water_balance()["work_in_process"], 80)
        w.finish_treatment("job", "product", 70, at=2)
        w.request_water("d", "parks", "irrigation", 60, 20, at=2)
        self.assert_blocked("product_sample_required", w.allocate_water, "a", "d", "product", 50, at=2)
        w.record_quality("s1", "product", 2, 3, at=3)
        w.allocate_water("a", "d", "product", 50, at=3)
        self.assertEqual(w.product("product", at=3)["available_liters"], 20)
        self.assertEqual(w.water_balance()["process_waste"], 10)
        self.assertEqual(w.water_balance()["difference"], 0)

    def test_recheck_quality_on_partial_dispatch_and_release_unshipped_commitment(self):
        self.delivery()
        w = self.works
        self.assert_blocked("product_sample_expired", w.ship_water, "later", "a", 10, at=14)
        w.record_quality("s2", "product", 15, 80, at=14)
        w.ship_water("later", "a", 10, at=15)
        w.release_allocation("a", at=16)
        self.assertEqual(w.product("product", at=16)["available_liters"], 20)
        self.assertEqual(w.demand("d", at=21)["overdue_liters"], 10)
        w.request_water("process", "cleaning", "process", 10, 30, at=16)
        self.assert_blocked("quality_not_suitable", w.allocate_water, "b", "process", "product", 10, at=16)

    def test_hold_after_delivery_keeps_custody_and_cannot_be_cleared_by_stock_retest(self):
        self.delivery()
        w = self.works
        w.record_consumption("ship", 10, at=7)
        w.hold_product("product", "laboratory investigation", at=8)
        self.assert_blocked("product_held", w.ship_water, "blocked", "a", 10, at=8)
        self.assert_blocked("recall_blocks_use", w.record_consumption, "ship", 1, at=8)
        w.record_quality("retest", "product", 1, 1, at=9)
        w.clear_product_hold("product", at=9)
        self.assertIsNone(w.recall("ship").closed_at)
        self.assert_blocked("wrong_custodian", w.acknowledge_recall, "ship", "other", at=9)
        w.acknowledge_recall("ship", "parks", at=10)
        self.assert_blocked("water_still_in_custody", w.close_recall, "ship", at=10)
        w.receive_return("return", "ship", 30, at=11)
        self.assert_blocked("consumed_water_requires_investigation", w.close_recall, "ship", at=11)
        w.close_recall("ship", at=12, exposure_reference="site-inspection-17")
        self.assertEqual(w.recall("ship").closed_at, 12)
        self.assertEqual(w.shipment("ship").returned, 30)
        self.assertEqual(w.water_balance()["difference"], 0)

    def test_return_is_not_fresh_stock_and_reprocessing_preserves_conservation(self):
        self.delivery()
        w = self.works
        w.receive_return("r", "ship", 20, at=7)
        self.assertEqual(w.product("product", at=7)["available_liters"], 10)
        self.assertEqual(w.water_balance()["return_storage"], 20)
        w.begin_reprocessing("j2", "A", "r", 20, at=8)
        self.assertEqual(w.return_lot("r").processed, 20)
        w.finish_treatment("j2", "p2", 18, at=9)
        self.assertEqual(w.product("p2", at=9)["latest_sample"], None)
        self.assert_blocked("return_already_processed", w.begin_reprocessing, "j3", "A", "r", 1, at=10)
        self.assertEqual(w.water_balance()["process_waste"], 12)
        self.assertEqual(w.water_balance()["difference"], 0)

    def test_isolation_during_live_processing_requires_actual_disposition_then_service(self):
        w = self.works
        w.begin_treatment("job", "A", "north", 100, at=1)
        w.isolate_train("A", "pressure loss", at=2)
        self.assert_blocked("train_isolated", w.finish_treatment, "job", "product", 90, at=3)
        self.assert_blocked("active_water_requires_disposition", w.service_train, "A", "repair-1", at=3)
        w.abort_treatment("job", at=4)
        self.assertEqual(w.water_balance()["process_waste"], 100)
        w.service_train("A", "repair-1", at=5)
        w.begin_treatment("next", "A", "north", 100, at=6)
        w.finish_treatment("next", "next-product", 95, at=7)
        self.assertEqual(w.train("A").service_count, 1)
        self.assertEqual(w.water_balance()["difference"], 0)

    def test_filter_capacity_rejects_before_raw_water_changes(self):
        self.produce(100, 90)
        before = self.raw.history()
        self.assert_blocked("filter_service_required", self.works.begin_treatment,
                            "next", "A", "north", 51, at=4)
        self.assertEqual(self.raw.history(), before)
        self.works.service_train("A", "changed-filter", at=4)
        self.works.begin_treatment("next", "A", "north", 51, at=5)
        self.assertEqual(self.raw.volume("north"), 49)

    def test_cancellation_releases_only_undelivered_water(self):
        self.delivery()
        w = self.works
        w.cancel_request("d", at=7)
        self.assertEqual(w.product("product", at=7)["available_liters"], 30)
        self.assertEqual(w.shipment("ship").custody, 40)
        self.assert_blocked("demand_cancelled", w.ship_water, "other", "a", 1, at=7)
        w.receive_return("r", "ship", 10, at=8)
        self.assertEqual(w.shipment("ship").custody, 30)
        self.assertEqual(w.water_balance()["difference"], 0)

    def test_two_customer_allocations_cannot_double_commit_product(self):
        self.produce()
        w = self.works
        for identifier in ("d1", "d2"):
            w.request_water(identifier, identifier, "irrigation", 50, 20, at=4)

        def allocate(identifier):
            try:
                w.allocate_water(identifier, identifier, "product", 50, at=5)
                return True
            except OperationRejected as exc:
                self.assertIn("product_already_committed", exc.reasons)
                return False

        with ThreadPoolExecutor(max_workers=2) as executor:
            self.assertEqual(sum(executor.map(allocate, ("d1", "d2"))), 1)
        self.assertEqual(w.product("product", at=5)["available_liters"], 20)

    def test_failed_treatment_intake_leaves_train_available_and_clock_unadvanced(self):
        w = self.works
        with self.assertRaises(KeyError):
            w.begin_treatment("bad", "A", "missing", 10, at=10)
        self.assertIsNone(w.train("A").active_job)
        self.assertEqual(w.train("A").used_liters, 0)
        w.begin_treatment("valid", "A", "north", 10, at=1)
        self.assertEqual(w.work_order("valid").raw_liters, 10)

    def test_invalid_results_do_not_finish_or_mutate_batch(self):
        w = self.works
        w.begin_treatment("job", "A", "north", 20, at=1)
        self.assert_blocked("output_exceeds_input", w.finish_treatment, "job", "p", 21, at=2)
        self.assertEqual(w.work_order("job").status, "running")
        w.finish_treatment("job", "p", 18, at=2)
        with self.assertRaises(ValueError):
            w.record_quality("bad", "p", True, 2, at=3)
        self.assertIsNone(w.product("p", at=3)["latest_sample"])

    def test_failed_analytical_result_recalls_actual_shipments_and_blocks_reservations(self):
        self.delivery()
        w = self.works
        w.record_quality("failed", "product", 25, 110, at=7)
        self.assertTrue(w.product("product", at=7)["held"])
        self.assertEqual(w.recall("ship").reason, "analytical_failure")
        self.assertEqual(w.handover(at=7)["custody"][0]["custody_liters"], 40)
        self.assert_blocked("fresh_passing_sample_required", w.clear_product_hold, "product", at=8)

    def test_same_second_hold_requires_a_subsequent_analytical_record(self):
        self.produce()
        w = self.works
        w.hold_product("product", "vessel seal", at=3)
        self.assert_blocked("fresh_passing_sample_required", w.clear_product_hold, "product", at=3)
        w.record_quality("subsequent", "product", 1, 1, at=3)
        w.clear_product_hold("product", at=3)
        self.assertFalse(w.product("product", at=3)["held"])

    def test_raw_outfall_transfer_and_treatment_remain_separate_in_balance(self):
        self.raw.transfer("north", "south", 30, at=0)
        self.raw.record_sample("south", passed=True, at=0)
        self.raw.discharge("south", 10, at=0)
        self.produce()
        balance = self.works.water_balance()
        self.assertEqual(balance["controlled_outfall"], 10)
        self.assertEqual(self.raw.water_totals()["treatment_withdrawal"], 80)
        self.assertEqual(balance["raw_storage"], 110)
        self.assertEqual(balance["difference"], 0)

    def test_whole_shift_demonstration_conserves_external_inflow(self):
        result = demonstration()
        self.assertEqual(result["balance"]["inflow"], 120)
        self.assertEqual(result["balance"]["overflow"], 20)
        self.assertEqual(result["balance"]["difference"], 0)
        self.assertEqual(result["recall"]["closed_at"], 10)

    def urgent_site(self, *, split_c=False, d_liters=6, keep_c=False):
        """A makes 8 L (2 already shipped to jia); B is fully held by yi."""
        raw = FacilityLedger({"north": 200}, period_seconds=100,
                             discharge_limit=10, sample_max_age_seconds=100)
        raw.inflow("north", 100, at=0)
        works = StormwaterWorks(raw, quality_max_age_seconds=10)
        works.register_train("T", 200, 1000, at=0)
        sizes = {"A": 8, "B": 6, "D": d_liters}
        sizes.update({"C1": 3, "C2": 3} if split_c else {"C": 6})
        for batch, liters in sizes.items():
            works.begin_treatment("job-" + batch, "T", "north", liters, at=1)
            works.finish_treatment("job-" + batch, batch, liters, at=1)
        for batch in ("C1", "C2") if split_c else ("C",):
            works.record_quality("s-" + batch, batch, 15, 80, at=2)
        works.record_quality("s-A", "A", 3, 5, at=8)
        works.record_quality("s-B", "B", 15, 80, at=8)
        works.record_quality("s-D", "D", 15, 80, at=8)
        works.request_water("d-jia", "jia", "irrigation", 8, 15, at=8)
        works.allocate_water("a-jia", "d-jia", "A", 8, at=8)
        works.ship_water("old-jia", "a-jia", 2, at=9)
        works.request_water("d-yi", "yi", "irrigation", 6, 15, at=9)
        works.allocate_water("a-yi", "d-yi", "B", 6, at=9)
        if keep_c:
            works.request_water("d-keep", "keep", "irrigation", 6, 15, at=9)
            works.allocate_water("a-keep", "d-keep", "C", 6, at=9)
        works.request_water("urgent", "plant", "process", 6, 15, at=9)
        return works

    @staticmethod
    def urgent_plan(*, split_c=False):
        jia = ["B", "C1", "C2"] if split_c else ["B", "C"]
        return (("a-jia", tuple(jia), 12), ("a-yi", ("D",), 12))

    def test_urgent_order_prefers_one_sheet_and_meets_expected_pickup(self):
        works = self.urgent_site()
        handed = works.accept_urgent_water("a-urgent", "urgent", "A",
                                           self.urgent_plan(), at=10)
        self.assertEqual([(t.allocation_id, t.from_batch, t.to_batch)
                          for t in handed.transfers], [("a-jia", "A", "C")])
        self.assertEqual(works.demand("urgent", at=10)["reserved"], 6)
        self.assertEqual(works._reuse.allocations["a-yi"].batch_id, "B")

        # The whole unshipped remainder continues on one batch, with that batch's
        # recorded result, while the old paperwork keeps its actual batch/sample.
        picked = works.ship_water("new-jia", "a-jia", 6, at=12)
        self.assertEqual((picked.batch_id, picked.sample_id), ("C", "s-C"))
        self.assertEqual((works.shipment("old-jia").batch_id,
                          works.shipment("old-jia").sample_id), ("A", "s-A"))
        self.assertEqual(works.demand("d-jia", at=12)["uncovered"], 0)
        self.assertEqual(works.water_balance()["difference"], 0)

    def test_one_late_minute_blocks_the_short_plan_but_not_the_cascaded_plan(self):
        direct = self.urgent_site()
        direct.accept_urgent_water("a-urgent", "urgent", "A", self.urgent_plan(), at=10)
        self.assert_blocked("product_sample_expired", direct.ship_water,
                            "late", "a-jia", 6, at=13)

        cascaded = self.urgent_site(split_c=True)
        handed = cascaded.accept_urgent_water("a-urgent", "urgent", "A",
                                              self.urgent_plan(split_c=True), at=10)
        self.assertEqual([(t.allocation_id, t.from_batch, t.to_batch)
                          for t in handed.transfers],
                         [("a-jia", "A", "B"), ("a-yi", "B", "D")])
        # B's sample was filed at 8 s, so a 13 s pickup still has evidence.
        picked = cascaded.ship_water("late", "a-jia", 6, at=13)
        self.assertEqual((picked.batch_id, picked.sample_id), ("B", "s-B"))

    def test_split_replacement_cannot_be_pieced_together(self):
        works = self.urgent_site(split_c=True)
        works.accept_urgent_water("a-urgent", "urgent", "A",
                                  self.urgent_plan(split_c=True), at=10)
        # Neither 3 L batch alone can take jia's 6 L remainder; the only viable
        # plan routes jia through B while yi cascades to D.
        self.assertEqual(works._reuse.allocations["a-jia"].batch_id, "B")
        self.assertEqual(works._reuse.allocations["a-yi"].batch_id, "D")

    def test_urgent_order_is_all_or_nothing_and_leaves_old_paperwork_usable(self):
        works = self.urgent_site(split_c=True, d_liters=5)
        before = dict(works._reuse.allocations)
        history = works.history()
        balance = works.water_balance()
        self.assert_blocked("no_viable_transfer_plan", works.accept_urgent_water,
                            "a-urgent", "urgent", "A", self.urgent_plan(split_c=True), at=10)
        self.assertEqual(before, works._reuse.allocations)
        self.assertEqual(history, works.history())
        self.assertEqual(balance, works.water_balance())
        self.assertEqual(works.demand("urgent", at=10)["uncovered"], 6)
        kept = works.ship_water("old-rest", "a-jia", 6, at=12)
        self.assertEqual(kept.batch_id, "A")

    def test_unauthorised_sheet_is_never_moved_and_ordinary_allocations_cannot_take_it(self):
        works = self.urgent_site(keep_c=True)
        handed = works.accept_urgent_water("a-urgent", "urgent", "A",
                                           self.urgent_plan(), at=10)
        # C is held by a sheet outside the permission list, so the plan routes
        # jia through B and leaves that load sheet exactly where it was.
        self.assertEqual(works._reuse.allocations["a-keep"].batch_id, "C")
        self.assertEqual([(t.allocation_id, t.to_batch) for t in handed.transfers],
                         [("a-jia", "B"), ("a-yi", "D")])
        works.request_water("late-order", "other", "irrigation", 1, 15, at=10)
        self.assert_blocked("product_already_committed", works.allocate_water,
                            "steal", "late-order", "C", 1, at=10)

        works = self.urgent_site()
        works.accept_urgent_water("a-urgent", "urgent", "A", self.urgent_plan(), at=10)
        works.request_water("late-order", "other", "irrigation", 1, 15, at=10)
        for batch in ("A", "C"):
            self.assert_blocked("product_already_committed", works.allocate_water,
                                "steal-" + batch, "late-order", batch, 1, at=10)

    def test_holds_recall_the_physical_batch_and_never_double_charge_stock(self):
        works = self.urgent_site()
        works.accept_urgent_water("a-urgent", "urgent", "A", self.urgent_plan(), at=10)
        works.ship_water("new-jia", "a-jia", 6, at=12)
        before = works.water_balance()
        works.hold_product("A", "seal check", at=13)
        self.assertIsNone(works.recall("old-jia").closed_at)
        self.assertNotIn("new-jia", works._reuse.recalls)
        self.assertEqual(works.water_balance(), before)
        works.hold_product("C", "seal check", at=14)
        self.assertIsNone(works.recall("new-jia").closed_at)
        balance = works.water_balance()
        self.assertEqual(balance["difference"], 0)
        self.assertEqual(balance["customer_custody"], 8)
        self.assertEqual(balance["product_storage"], 18)
        self.assertEqual(works.product("A", at=14)["available_liters"], 0)
        self.assertEqual(works.product("C", at=14)["available_liters"], 0)


if __name__ == "__main__":
    unittest.main()
