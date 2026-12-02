from concurrent.futures import ThreadPoolExecutor
import threading
import unittest

from stormwater import FacilityLedger, RequestRejected
from rainworks import StormwaterWorks, OperationRejected
from rainworks.demo import demonstration


class CountingLedger(FacilityLedger):
    """Counts full-history snapshots taken through the public ``history`` entry."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.history_copies = 0

    def history(self):
        self.history_copies += 1
        return super().history()


class TrackingList(list):
    """A per-batch sample index that records every traversal of its own storage."""

    def __init__(self):
        super().__init__()
        self.traversals = 0

    def __iter__(self):
        self.traversals += 1
        return super().__iter__()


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

    def test_two_real_batches_dispatch_a_without_touching_b_evidence_or_pond_history(self):
        # Two batches of real produced water. Batch A's samples and pickup terms
        # are fixed; only batch B keeps accumulating evidence and raw-pond events.
        raw = CountingLedger({"north": 400, "south": 100}, period_seconds=100,
                             discharge_limit=30, sample_max_age_seconds=20)
        raw.inflow("north", 200, at=0)
        works = StormwaterWorks(raw, quality_max_age_seconds=10)
        works.register_train("A", 200, 300, at=0)
        works.begin_treatment("job-a", "A", "north", 80, at=1)
        works.finish_treatment("job-a", "batch-a", 70, at=2)
        works.begin_treatment("job-b", "A", "north", 80, at=3)
        works.finish_treatment("job-b", "batch-b", 70, at=4)
        works.record_quality("a1", "batch-a", 2, 3, at=5)
        # Batch B already carries real evidence of its own before A is served.
        works.record_quality("b5", "batch-b", 1, 1, at=5)
        works.request_water("d", "parks", "process", 60, 40, at=6)
        works.allocate_water("al", "d", "batch-a", 60, at=7)
        works.ship_water("sh", "al", 40, at=8)

        tracked_index = works._quality._by_batch
        for batch_id in ("batch-a", "batch-b"):
            tracked = TrackingList()
            tracked.extend(tracked_index[batch_id])
            tracked_index[batch_id] = tracked

        raw.history_copies = 0
        # product lookup, allocation and shipment for A must not scan B's samples.
        view = works.product("batch-a", at=9)
        works.request_water("d2", "parks", "process", 10, 40, at=9)
        works.allocate_water("al2", "d2", "batch-a", 10, at=9)
        works.ship_water("sh2", "al2", 10, at=9)

        self.assertGreater(tracked_index["batch-a"].traversals, 0)
        # B's own index storage is never read while dispatching A.
        self.assertEqual(tracked_index["batch-b"].traversals, 0)
        self.assertEqual(view["latest_sample"].id, "a1")
        # No works operation may copy or scan the full raw-pond history. The
        # counter is read before any explicit public history snapshot below.
        self.assertEqual(raw.history_copies, 0)

        # Only afterwards does batch B keep accumulating evidence; A's dispatch
        # path was already proven independent of B's growing storage.
        for stamp in range(10, 20):
            works.record_quality(f"b{stamp}", "batch-b", 1, 1, at=stamp)
        # The raw pond history also keeps growing through the original ledger
        # interface, yet serving A never copies or scans it.
        raw.inflow("south", 1, at=20)
        self.assertEqual(raw.history_copies, 0)
        # More B evidence never makes A's dispatch read B's per-batch index.
        self.assertEqual(tracked_index["batch-b"].traversals, 0)
        self.assertEqual(works.product("batch-a", at=20)["latest_sample"].id, "a1")
        # The public history query still returns the complete snapshot.
        snapshot = raw.history()
        self.assertEqual(len(snapshot), len(tuple(raw.history())))
        self.assertGreaterEqual(raw.history_copies, 1)
        self.assertEqual(len(works.history()), works.history()[-1].sequence)

    def test_dispatch_reruns_evidence_and_past_sample_view_stays_read_only(self):
        # Dedicated facility whose samples stay valid for exactly 2 seconds.
        raw = FacilityLedger({"north": 200}, period_seconds=100,
                            discharge_limit=30, sample_max_age_seconds=20)
        raw.inflow("north", 200, at=0)
        works = StormwaterWorks(raw, quality_max_age_seconds=2)
        works.register_train("A", 100, 150, at=0)
        works.begin_treatment("job", "A", "north", 60, at=1)
        works.finish_treatment("job", "batch-a", 50, at=2)
        # Process-water order, valid sample registered at second 8, validity 2s.
        works.record_quality("old", "batch-a", 2, 3, at=8)
        works.request_water("d", "cleaning", "process", 50, 30, at=9)
        works.allocate_water("al", "d", "batch-a", 50, at=9)
        # At second 10 the second-8 sample is still exactly at the age limit.
        first = works.ship_water("sh1", "al", 20, at=10)
        self.assertEqual(first.sample_id, "old")

        # New same-second evidence: turbidity 6 fails the process limit (<=5),
        # bacteria 5 passes (<=10). It still passes irrigation, so no hold.
        works.record_quality("new", "batch-a", 6, 5, at=10)
        self.assertFalse(works.product("batch-a", at=10)["held"])
        with self.assertRaises(OperationRejected) as caught:
            works.ship_water("sh2", "al", 20, at=10)
        self.assertIn("quality_not_suitable", caught.exception.reasons)
        allocation = works._reuse.allocations["al"]
        self.assertEqual(allocation.reserved, 30)
        self.assertEqual(works.shipment("sh1").sample_id, "old")

        # The historical time parameter only rewinds the sample view.
        past = works.product("batch-a", at=9)
        self.assertEqual(past["latest_sample"].id, "old")
        # Inventory and hold fields still describe the current state.
        self.assertFalse(past["held"])
        self.assertEqual(past["available_liters"], 0)
        current = works.product("batch-a", at=10)
        self.assertEqual(current["latest_sample"].id, "new")

    def test_works_and_raw_ledger_share_one_non_decreasing_commit_order(self):
        raw = self.raw
        w = self.works
        raw.inflow("south", 40, at=0)
        w.begin_treatment("job", "A", "north", 60, at=1)
        w.finish_treatment("job", "batch-a", 50, at=2)
        w.record_quality("s1", "batch-a", 2, 3, at=3)
        w.request_water("d", "parks", "irrigation", 30, 40, at=4)
        w.allocate_water("al", "d", "batch-a", 30, at=5)
        w.ship_water("sh", "al", 20, at=10)
        south_before = raw.volume("south")
        history_before = raw.history()

        # Backfilling an earlier inflow after the second-10 shipment is rejected;
        # neither the pond volume nor the ledger history moves.
        with self.assertRaises(RequestRejected) as caught:
            raw.inflow("south", 5, at=9)
        self.assertIn("out_of_order", caught.exception.reasons)
        self.assertEqual(raw.volume("south"), south_before)
        self.assertEqual(raw.history(), history_before)

        # A failing operation does not occupy the time watermark.
        with self.assertRaises(RequestRejected):
            raw.transfer("south", "north", 9999, at=20)
        self.assertEqual(raw.last_event_at, 10)
        # The legal second-11 inflow still lands after the failed second-20 try.
        raw.inflow("south", 6, at=11)
        self.assertEqual(raw.volume("south"), south_before + 6)
        self.assertEqual(raw.last_event_at, 11)

        # Same-second requests keep committing consecutively.
        raw.inflow("south", 1, at=11)
        w.record_consumption("sh", 5, at=11)
        self.assertEqual(raw.last_event_at, 11)

        # Internal treatment intake obeys the same cross-ledger order and keeps
        # its original accounting: real withdrawal, no outfall quota consumed.
        north_before = raw.volume("north")
        w.begin_treatment("job2", "A", "north", 20, at=12)
        self.assertEqual(raw.volume("north"), north_before - 20)
        self.assertEqual(raw.water_totals()["treatment_withdrawal"], 80)
        with self.assertRaises(OperationRejected):
            w.begin_treatment("late", "A", "north", 1, at=11)

    def test_overlapping_shipment_takes_exclusive_commit_right_before_qualifying(self):
        # Fixed concurrent input:
        #   * a fully qualified shipment requests 5 liters at second 10, then
        #     pauses after reading its qualification evidence;
        #   * another thread requests a raw inflow at second 20 during the pause.
        # Chosen route (pessimistic): the shipment acquires the exclusive commit
        # lock before checking, so the inflow waits for it to land. Both succeed
        # and the customer gains 5 liters of custody.
        #
        # The alternative route -- a revocable check that only competes at commit
        # time -- would let the second-20 inflow append first. On resuming, the
        # second-10 shipment would fail with out_of_order against the advanced
        # watermark, leaving the shipment order unwritten, customer custody and
        # the allocation's reserved amount unchanged.
        raw = self.raw
        w = self.works
        w.begin_treatment("job", "A", "north", 40, at=1)
        w.finish_treatment("job", "batch-a", 30, at=2)
        w.record_quality("s1", "batch-a", 2, 3, at=8)
        w.request_water("d", "cleaning", "process", 20, 40, at=9)
        w.allocate_water("al", "d", "batch-a", 20, at=9)

        commit_lock = raw.commit_order.lock
        self.assertIs(w._lock, commit_lock)
        self.assertIs(w._order, raw.commit_order)

        qualified = threading.Event()
        release = threading.Event()
        inflow_ready = threading.Event()
        inflow_go = threading.Event()
        original_check = w._quality.check

        def pausing_check(batch_id, purpose, at):
            sample = original_check(batch_id, purpose, at)
            qualified.set()
            # Held while the shipment owns the commit lock; released by the test.
            # No timeout: the main thread never blocks while this is outstanding.
            release.wait()
            return sample

        def ship():
            w._quality.check = pausing_check
            try:
                return w.ship_water("sh", "al", 5, at=10)
            finally:
                w._quality.check = original_check

        def inflow():
            inflow_ready.set()
            # Rendezvous: the thread does not touch the commit lock until the
            # main thread opens this gate. Synchronization is by events, never by
            # sleeping to guess which thread runs first.
            inflow_go.wait()
            return raw.inflow("south", 7, at=20)

        with ThreadPoolExecutor(max_workers=2) as executor:
            ship_future = executor.submit(ship)
            # The shipment takes the exclusive commit lock before any
            # qualification work and is now paused inside that held lock.
            self.assertTrue(qualified.wait(5))
            self.assertFalse(commit_lock.acquire(blocking=False))

            inflow_future = executor.submit(inflow)
            self.assertTrue(inflow_ready.wait(5))
            # Deterministic overlap window: the shipment provably holds the
            # commit lock while the inflow is still parked at its gate. Read
            # state through lock-free internals here -- calling any public
            # locking ledger method would block on the lock the shipment holds.
            self.assertFalse(commit_lock.acquire(blocking=False))
            self.assertEqual(raw.commit_order.watermark, 9)
            self.assertEqual(raw._ponds["south"].volume, 0)

            # Let the inflow contend. Under pessimistic ordering it blocks on the
            # held lock; releasing the paused shipment then lets it commit first.
            inflow_go.set()
            release.set()
            shipment = ship_future.result()
            inflow_event = inflow_future.result()

        self.assertEqual(shipment.liters, 5)
        self.assertEqual(shipment.sample_id, "s1")
        self.assertEqual(inflow_event.stored, 7)
        self.assertEqual(raw.volume("south"), 7)
        self.assertEqual(w.shipment("sh").custody, 5)
        self.assertEqual(w._reuse.allocations["al"].reserved, 15)
        self.assertEqual(raw.last_event_at, 20)
        self.assertEqual(w.water_balance()["difference"], 0)


if __name__ == "__main__":
    unittest.main()
