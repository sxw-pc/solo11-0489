from concurrent.futures import ThreadPoolExecutor
import unittest

from stormwater import FacilityLedger, RequestRejected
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


class IsolatedHandoverTests(unittest.TestCase):
    """Field acceptance for handing isolated water to a spare train or a pond.

    The shift used throughout this class is the pressure-loss failure:
    train A was isolated holding 8 litres from the north pond. Spare train B is
    free, accepts at most 6 litres per batch and has filter life for 8 more
    litres. The south pond holds 5 litres, has 7 litres of free capacity and one
    valid passing sample. A controlled discharge of those 5 litres is due after
    this repair work but before B's first batch can complete. The facility's
    period quota is ample.
    """

    def setUp(self):
        self.raw = FacilityLedger({"north": 60, "south": 12}, period_seconds=100,
            discharge_limit=40, sample_max_age_seconds=100)
        self.raw.inflow("north", 100, at=0)   # 60 stored, 40 overflow.
        self.raw.inflow("south", 5, at=0)
        self.raw.record_sample("south", passed=True, at=0)
        self.works = StormwaterWorks(self.raw, quality_max_age_seconds=100)
        self.works.register_train("A", 20, 20, at=0)
        self.works.register_train("B", 6, 8, at=0)

    def assert_blocked(self, reason, operation, *args, **kwargs):
        before = self.works.history()
        balance = self.works.water_balance()
        with self.assertRaises(OperationRejected) as caught:
            operation(*args, **kwargs)
        self.assertIn(reason, caught.exception.reasons)
        self.assertEqual(before, self.works.history())
        self.assertEqual(balance, self.works.water_balance())

    def isolate_a_with_eight(self):
        w = self.works
        w.begin_treatment("job-A", "A", "north", 8, at=1)
        w.isolate_train("A", "pressure loss", at=2)
        self.assertEqual(self.raw.volume("north"), 52)

    def assert_untouched(self, reason, operation, *args, **kwargs):
        before = (self.works.history(), self.works.water_balance(),
                  tuple(self.works.transfers_for("job-A")),
                  self.raw.history(), self.works.train("A"), self.works.train("B"),
                  self.raw.pond_levels())
        with self.assertRaises(OperationRejected) as caught:
            operation(*args, **kwargs)
        self.assertIn(reason, caught.exception.reasons)
        after = (self.works.history(), self.works.water_balance(),
                 tuple(self.works.transfers_for("job-A")),
                 self.raw.history(), self.works.train("A"), self.works.train("B"),
                 self.raw.pond_levels())
        self.assertEqual(before, after)

    def transfer_six_to_b(self):
        self.works.transfer_isolated_water(
            "handover-1", "job-A", 6, destination_train="B",
            destination_job="job-B", at=3)

    def test_default_advice_keeps_pending_discharge_and_defers_service(self):
        """Default recommendation, using this shift's numbers.

        It keeps six litres in processing on B and holds the remaining two for
        B's next batch, so the south pond's valid sample survives and its due
        five-litre discharge still happens. What it costs: A remains unavailable
        for service until B completes and accepts the second handover, while the
        alternative of returning the two litres immediately would free A for
        service now at the price of blocking the south discharge until a new
        sample is taken. Both routes are permitted; only the recommendation is
        fixed, and it never moves water by itself.
        """
        self.isolate_a_with_eight()
        w = self.works
        before = (w.water_balance(), self.raw.history())
        advice, = w.disposal_advice(at=2)
        after = (w.water_balance(), self.raw.history())
        self.assertEqual((before, after), (before, before))

        self.assertEqual(advice["remaining_liters"], 8)
        train_option, = [d for d in advice["destinations"] if d["kind"] == "train"]
        self.assertEqual((train_option["train_id"], train_option["liters"]), ("B", 6))
        self.assertEqual(advice["recommended"], train_option)
        south_option, = [d for d in advice["destinations"] if d.get("pond_id") == "south"]
        # The pond has room for exactly 7 of the 8 litres, but taking them would
        # invalidate the sample needed for the pending 5-litre discharge.
        self.assertEqual((south_option["liters"], south_option["blocks_pending_discharge"]),
                         (7, True))
        self.assertEqual(advice["deferred"]["train_id"], "B")
        self.assertEqual(advice["deferred"]["liters"], 2)

        # Walking the recommended route: B takes 6, the last 2 wait for B.
        self.transfer_six_to_b()
        self.assertEqual(w.work_order("job-A").moved_liters, 6)
        self.assert_blocked("active_water_requires_disposition",
                            w.service_train, "A", "repair-1", at=3)
        w.finish_treatment("job-B", "batch-B", 5, at=4)
        w.transfer_isolated_water("handover-2", "job-A", 2, destination_train="B",
                                  destination_job="job-B-2", at=5)
        self.assertEqual(w.work_order("job-A").status, "transferred")
        self.assertIsNone(w.train("A").active_job)
        w.service_train("A", "repair-1", at=6)

        # The south pond kept its sample, so the due discharge goes through.
        self.assertEqual(self.raw.discharge_reasons("south", 5, at=7), ())
        self.raw.discharge("south", 5, at=7)
        self.assertEqual(self.raw.volume("south"), 0)
        self.assertEqual(w.product("batch-B", at=7)["available_liters"], 5)
        self.assertEqual(w.water_balance()["difference"], 0)

        # The operator is free to choose the other route instead: B still takes 6,
        # but the remaining 2 go straight back to south so A can be serviced now.
        other_raw = FacilityLedger({"north": 60, "south": 12}, period_seconds=100,
            discharge_limit=40, sample_max_age_seconds=100)
        other_raw.inflow("north", 100, at=0)
        other_raw.inflow("south", 5, at=0)
        other_raw.record_sample("south", passed=True, at=0)
        other = StormwaterWorks(other_raw, quality_max_age_seconds=100)
        other.register_train("A", 20, 20, at=0)
        other.register_train("B", 6, 8, at=0)
        other.begin_treatment("job-A", "A", "north", 8, at=1)
        other.isolate_train("A", "pressure loss", at=2)
        other.transfer_isolated_water("handover-1", "job-A", 6, destination_train="B",
                                      destination_job="job-B", at=3)
        other.transfer_isolated_water("handover-2", "job-A", 2, destination_pond="south", at=4)
        other.service_train("A", "repair-2", at=5)
        self.assertEqual(other_raw.discharge_reasons("south", 5, at=6),
                         ("sample_required",))
        with self.assertRaises(RequestRejected) as caught:
            other_raw.discharge("south", 5, at=6)
        self.assertEqual(caught.exception.reasons, ("sample_required",))
        other.finish_treatment("job-B", "batch-B", 5, at=7)
        self.assertEqual(other.water_balance()["difference"], 0)

    def test_rejection_at_submission_keeps_both_fields_unchanged(self):
        self.isolate_a_with_eight()
        w = self.works
        # Receiving pond full at submission time.
        self.raw.inflow("south", 7, at=2)
        self.assertEqual(self.raw.volume("south"), 12)
        self.assert_untouched("insufficient_capacity", w.transfer_isolated_water,
            "full-pond", "job-A", 2, destination_pond="south", at=3)
        # The source may not be the destination.
        self.assert_untouched("destination_train_is_source", w.transfer_isolated_water,
            "same-train", "job-A", 6, destination_train="A",
            destination_job="job-A-2", at=3)
        # Request greater than the remaining water.
        self.assert_untouched("transfer_exceeds_remaining", w.transfer_isolated_water,
            "too-much", "job-A", 9, destination_train="B",
            destination_job="job-B", at=3)
        # Spare train fails batch capacity or remaining filter life.
        self.works.begin_treatment("other", "B", "north", 2, at=3)
        self.assert_untouched("train_busy", w.transfer_isolated_water,
            "busy", "job-A", 6, destination_train="B", destination_job="job-B", at=4)
        # The spare must be free of water: either a displaced order or a later
        # removal that leaves the train free again works for this check.
        w.finish_treatment("other", "other-batch", 1, at=4)
        self.assert_untouched("batch_capacity_exceeded", w.transfer_isolated_water,
            "over-batch", "job-A", 7, destination_train="B",
            destination_job="job-B", at=5)
        self.assert_untouched("filter_service_required", w.transfer_isolated_water,
            "spent-filter", "job-A", 7, destination_train="B",
            destination_job="job-B", at=5)
        # A request beyond the 8 litres currently held is refused even when the
        # spare train itself could take that many; both limits are checked.
        w.service_train("B", "fresh-filter", at=5)
        self.assert_untouched("transfer_exceeds_remaining", w.transfer_isolated_water,
            "too-much-free", "job-A", 9, destination_train="B",
            destination_job="job-B", at=5)

    def test_spare_train_handover_creates_new_order_without_new_raw_withdrawal(self):
        self.isolate_a_with_eight()
        w = self.works
        before = self.raw.water_totals()
        self.transfer_six_to_b()
        after = self.raw.water_totals()
        self.assertEqual(after["treatment_withdrawal"], before["treatment_withdrawal"])
        self.assertEqual(after["raw_storage"], before["raw_storage"])
        transfer = w.transfer("handover-1")
        self.assertEqual((transfer.source_job, transfer.destination_job, transfer.liters),
                         ("job-A", "job-B", 6))
        order = w.work_order("job-B")
        self.assertEqual((order.raw_liters, order.source_kind, order.source_id),
                         (6, "transfer", "job-A"))
        # Source keeps its original intake and reports where the water went.
        source = w.work_order("job-A")
        self.assertEqual((source.raw_liters, source.moved_liters, source.remaining_liters),
                         (8, 6, 2))
        self.assertEqual(w.train("B").used_liters, 6)
        self.assertEqual(w.train("A").used_liters, 8)   # Filter life is not returned.
        self.assertIsNotNone(w.train("A").isolation)
        self.assertEqual(w.train("A").active_job, "job-A")

        w.finish_treatment("job-B", "batch-B", 5, at=4)
        self.assertEqual(w.work_order("job-B").waste_liters, 1)
        self.assertEqual(w.product("batch-B", at=4)["batch"].liters, 5)
        self.assertEqual(w.water_balance()["difference"], 0)

    def test_partial_handover_keeps_train_occupied_until_last_litre(self):
        self.isolate_a_with_eight()
        w = self.works
        self.transfer_six_to_b()
        self.assert_blocked("active_water_requires_disposition",
                            w.service_train, "A", "repair-1", at=3)
        self.assertEqual(w.train("A").active_job, "job-A")

        w.transfer_isolated_water("handover-2", "job-A", 2, destination_pond="south", at=4)
        self.assertEqual(w.work_order("job-A").status, "transferred")
        self.assertEqual(w.work_order("job-A").moved_liters, 8)
        self.assertEqual(w.train("A").active_job, None)
        self.assertIsNotNone(w.train("A").isolation)      # Physical isolation remains.
        self.assertEqual(w.train("A").used_liters, 8)     # Consumed filter life remains.
        w.service_train("A", "repair-1", at=5)
        self.assertIsNone(w.train("A").isolation)
        self.assertEqual(w.train("A").used_liters, 0)
        self.assertEqual(w.train("A").service_count, 1)
        self.assertEqual(w.water_balance()["difference"], 0)

    def test_pond_return_needs_whole_request_and_invalidates_sample(self):
        self.isolate_a_with_eight()
        w = self.works
        # South has exactly 7 free litres, so a 2-litre return fits.
        w.transfer_isolated_water("handover-1", "job-A", 6, destination_train="B",
                                  destination_job="job-B", at=3)
        self.raw.record_sample("north", passed=True, at=3)
        w.transfer_isolated_water("handover-2", "job-A", 2, destination_pond="south", at=4)
        self.assertEqual(self.raw.volume("south"), 7)
        self.assertEqual(self.raw.volume("south") + self.raw.volume("north"), 59)
        self.assertEqual(self.raw.discharge_reasons("south", 5, at=4), ("sample_required",))
        with self.assertRaises(RequestRejected) as caught:
            self.raw.discharge("south", 5, at=4)
        self.assertEqual(caught.exception.reasons, ("sample_required",))
        # Quota and overflow are untouched by the internal return.
        self.assertEqual(self.raw.period_totals(4).controlled, 0)
        self.assertEqual(self.raw.period_totals(4).overflow, 40)
        self.assertEqual(self.raw.period_totals(4).remaining, 40)
        self.assertEqual(w.water_balance()["controlled_outfall"], 0)
        self.assertEqual(w.water_balance()["overflow"], 40)

    def test_later_inflow_makes_return_whole_request_rejected(self):
        self.isolate_a_with_eight()
        w = self.works
        self.transfer_six_to_b()
        # A normal inflow fills south to its 12-litre capacity before the return.
        self.raw.inflow("south", 7, at=3)
        self.assertEqual(self.raw.volume("south"), 12)
        self.assert_untouched("insufficient_capacity", w.transfer_isolated_water,
            "handover-2", "job-A", 2, destination_pond="south", at=4)
        self.assertEqual(w.work_order("job-A").moved_liters, 6)
        self.assertEqual(w.work_order("job-A").status, "running")
        self.assertIsNotNone(w.train("A").active_job)
        self.assert_blocked("active_water_requires_disposition",
                            w.service_train, "A", "repair-1", at=4)
        # B keeps its six litres and still produces five.
        w.finish_treatment("job-B", "batch-B", 5, at=5)
        self.assertEqual(w.product("batch-B", at=5)["available_liters"], 5)
        # The remaining two litres can only be aborted, so they are this order's loss.
        w.abort_treatment("job-A", at=6)
        self.assertEqual(w.work_order("job-A").waste_liters, 2)
        w.service_train("A", "repair-1", at=7)
        self.assertEqual(w.train("A").used_liters, 0)
        losses = (w.work_order("job-A").waste_liters
                  + w.work_order("job-B").waste_liters)
        self.assertEqual(losses, 3)   # 2 litres abort loss + 1 litre process loss.
        self.assertEqual(w.water_balance()["process_waste"], 3)
        self.assertEqual(w.product("batch-B", at=7)["available_liters"], 5)
        self.assertEqual(w.water_balance()["difference"], 0)

    def test_service_then_finish_receiving_job_does_not_cancel_handover(self):
        self.isolate_a_with_eight()
        w = self.works
        self.transfer_six_to_b()
        w.transfer_isolated_water("handover-2", "job-A", 2, destination_pond="south", at=4)
        w.service_train("A", "repair-1", at=5)   # A is emptied, B is still running.
        self.assertEqual(w.train("A").service_count, 1)
        self.assertEqual(w.work_order("job-B").status, "running")
        self.assertEqual(w.train("B").active_job, "job-B")
        w.finish_treatment("job-B", "batch-B", 5, at=6)
        self.assertEqual(w.product("batch-B", at=6)["batch"].liters, 5)
        self.assertEqual(w.water_balance()["difference"], 0)

    def test_pond_return_is_atomic_against_direct_inflow(self):
        self.isolate_a_with_eight()
        w = self.works
        self.transfer_six_to_b()
        self.raw.inflow("south", 2, at=3)      # 7 in south, 5 free.
        # A direct inflow arrives first and leaves only 1 free litre. The whole
        # 2-litre handover must be refused; nothing may be partly stored.
        self.raw.inflow("south", 4, at=4)      # 11 in south, 1 free.
        self.assert_untouched("insufficient_capacity", w.transfer_isolated_water,
            "handover-2", "job-A", 2, destination_pond="south", at=5)
        self.assertEqual(self.raw.volume("south"), 11)
        self.assertEqual(w.work_order("job-A").status, "running")
        self.assertEqual(w.train("A").active_job, "job-A")

        # Reverse the order: the handover commits first, then the same inflow
        # can only use what remains, spilling the rest to overflow.
        other_raw = FacilityLedger({"north": 60, "south": 12}, period_seconds=100,
            discharge_limit=40, sample_max_age_seconds=100)
        other_raw.inflow("north", 100, at=0)
        other_raw.inflow("south", 5, at=0)
        other_raw.record_sample("south", passed=True, at=0)
        other = StormwaterWorks(other_raw, quality_max_age_seconds=100)
        other.register_train("A", 20, 20, at=0)
        other.register_train("B", 6, 8, at=0)
        other.begin_treatment("job-A", "A", "north", 8, at=1)
        other.isolate_train("A", "pressure loss", at=2)
        other.transfer_isolated_water("handover-1", "job-A", 6,
            destination_train="B", destination_job="job-B", at=3)
        other_raw.inflow("south", 2, at=3)
        other.transfer_isolated_water("handover-2", "job-A", 2,
            destination_pond="south", at=4)
        self.assertEqual(other_raw.volume("south"), 9)
        event = other_raw.inflow("south", 4, at=5)
        self.assertEqual((event.stored, event.overflow), (3, 1))
        self.assertEqual(other_raw.volume("south"), 12)
        self.assertEqual(other.water_balance()["difference"], 0)

    def test_concurrent_pond_return_never_exceeds_capacity(self):
        self.isolate_a_with_eight()
        w = self.works
        self.transfer_six_to_b()
        self.raw.inflow("south", 2, at=3)      # 7 in south, 5 free.

        def attempt(operation):
            try:
                operation()
                return "accepted"
            except (OperationRejected, RequestRejected) as rejection:
                return rejection.reasons

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, (
                lambda: w.transfer_isolated_water("handover-2", "job-A", 2,
                                                  destination_pond="south", at=4),
                lambda: self.raw.inflow("south", 4, at=4),
            )))
        self.assertLessEqual(self.raw.volume("south"), 12)
        # If the inflow won, the handover is refused whole; otherwise both fit
        # and the surplus inflow becomes overflow rather than over-capacity.
        if results[1] == "accepted" and results[0] != "accepted":
            self.assertEqual(results[0], ("insufficient_capacity",))
            self.assertEqual(w.work_order("job-A").status, "running")
        else:
            self.assertEqual(results[0], "accepted")
        self.assertEqual(w.water_balance()["difference"], 0)

    def test_untouched_orders_keep_original_finish_and_abort_behaviour(self):
        w = self.works
        w.begin_treatment("plain", "A", "north", 8, at=1)
        self.assertEqual(w.work_order("plain").moved_liters, 0)
        self.assert_blocked("output_exceeds_input", w.finish_treatment,
                            "plain", "batch", 9, at=2)
        w.finish_treatment("plain", "batch", 7, at=2)
        self.assertEqual(w.work_order("plain").waste_liters, 1)
        self.assertEqual(w.work_order("plain").moved_liters, 0)

        w.register_train("C", 20, 20, at=2)
        w.begin_treatment("stopped", "C", "north", 8, at=3)
        w.abort_treatment("stopped", at=4)
        self.assertEqual(w.work_order("stopped").waste_liters, 8)
        self.assertEqual(w.work_order("stopped").moved_liters, 0)
        self.assertEqual(w.water_balance()["difference"], 0)

    def test_balance_holds_across_every_handover_route(self):
        self.isolate_a_with_eight()
        w = self.works
        self.transfer_six_to_b()
        self.assertEqual(w.water_balance()["difference"], 0)
        w.transfer_isolated_water("handover-2", "job-A", 2, destination_pond="south", at=4)
        self.assertEqual(w.water_balance()["difference"], 0)
        w.finish_treatment("job-B", "batch-B", 5, at=5)
        self.assertEqual(w.water_balance()["difference"], 0)
        # The source intake stays on record while all of it has left the train.
        self.assertEqual(w.work_order("job-A").raw_liters, 8)
        self.assertEqual(w.work_order("job-A").remaining_liters, 0)
        self.assertEqual(w.train("A").used_liters, 8)
        self.assertEqual(len(w.transfers_for("job-A")), 2)
        self.assertEqual(sum(t.liters for t in w.transfers_for("job-A")), 8)
        self.assertEqual(w.water_balance()["difference"], 0)


if __name__ == "__main__":
    unittest.main()
