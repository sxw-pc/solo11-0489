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


if __name__ == "__main__":
    unittest.main()
