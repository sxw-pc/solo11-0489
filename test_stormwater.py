import unittest
from concurrent.futures import ThreadPoolExecutor

from stormwater import FacilityLedger, PeriodTotals, RequestRejected


class FacilityLedgerTests(unittest.TestCase):
    def setUp(self):
        self.ledger = FacilityLedger(
            {"north": 20, "south": 10}, period_origin=100,
            period_seconds=60, discharge_limit=12, sample_max_age_seconds=10,
        )

    def assert_rejected(self, reasons, method, *args, **kwargs):
        before = self.ledger.history()
        with self.assertRaises(RequestRejected) as caught:
            method(*args, **kwargs)
        self.assertEqual(caught.exception.reasons, reasons)
        self.assertEqual(self.ledger.history(), before)

    def test_inflow_mass_balance_and_atomic_transfer(self):
        ledger = self.ledger
        inflow = ledger.inflow("north", 25, at=100)
        self.assertEqual((inflow.liters, inflow.stored, inflow.overflow), (25, 20, 5))
        ledger.inflow("south", 4, at=100)
        for liters, reasons in (
            (7, ("insufficient_capacity",)),
            (21, ("insufficient_volume", "insufficient_capacity")),
        ):
            self.assert_rejected(reasons, ledger.transfer, "north", "south", liters, at=100)
            self.assertEqual((ledger.volume("north"), ledger.volume("south")), (20, 4))
        ledger.transfer("north", "south", 6, at=100)
        self.assertEqual((ledger.volume("north"), ledger.volume("south")), (14, 10))
        self.assertEqual(ledger.period_totals(100), PeriodTotals(100, 160, 0, 5, 12))

    def test_inflow_and_transfer_require_replacement_sample(self):
        ledger = self.ledger
        ledger.inflow("north", 20, at=101)
        ledger.record_sample("north", passed=True, at=101)
        ledger.inflow("north", 1, at=101)  # All inflow overflows.
        self.assert_rejected(("sample_required",), ledger.discharge, "north", 1, at=101)
        ledger.record_sample("north", passed=True, at=102)
        ledger.record_sample("south", passed=True, at=102)
        ledger.transfer("north", "south", 5, at=102)
        self.assert_rejected(("sample_required",), ledger.discharge, "south", 1, at=102)
        ledger.discharge("north", 1, at=102)
        ledger.record_sample("south", passed=True, at=102)
        ledger.discharge("south", 1, at=102)

    def test_sample_failure_expiry_and_boundary(self):
        ledger = self.ledger
        ledger.inflow("north", 20, at=100)
        ledger.record_sample("north", passed=False, at=100)
        self.assert_rejected(("sample_failed",), ledger.discharge, "north", 1, at=110)
        self.assert_rejected(
            ("sample_expired", "sample_failed"), ledger.discharge, "north", 1, at=111,
        )
        ledger.record_sample("north", passed=True, at=111)
        ledger.discharge("north", 1, at=121)
        self.assert_rejected(("sample_expired",), ledger.discharge, "north", 1, at=122)
        self.assertEqual(ledger.volume("north"), 19)
        self.assertEqual(ledger.period_totals(122).controlled, 1)

    def test_shared_quota_overflow_and_period_rollover(self):
        ledger = self.ledger
        for pond in ("north", "south"):
            ledger.inflow(pond, 20, at=150)
            ledger.record_sample(pond, passed=True, at=150)
        ledger.discharge("north", 8, at=159)
        self.assert_rejected(
            ("discharge_limit_exceeded",), ledger.discharge, "south", 5, at=159,
        )
        self.assertEqual(ledger.volume("south"), 10)
        self.assertEqual(ledger.period_totals(159), PeriodTotals(100, 160, 8, 10, 4))
        ledger.discharge("south", 4, at=159)
        ledger.discharge("south", 6, at=160)
        self.assertEqual(ledger.period_totals(159), PeriodTotals(100, 160, 12, 10, 0))
        self.assertEqual(ledger.period_totals(160), PeriodTotals(160, 220, 6, 0, 6))

    def test_validation_and_event_order(self):
        ledger = self.ledger
        for liters in (True, 1.5, 0, -1):
            with self.assertRaises(ValueError):
                ledger.inflow("north", liters, at=100)
        self.assertEqual(ledger.history(), ())
        ledger.inflow("north", 2, at=101)
        self.assert_rejected(("out_of_order",), ledger.record_sample, "north", passed=True, at=100)
        self.assert_rejected(("insufficient_volume",), ledger.transfer, "north", "south", 3, at=103)
        ledger.record_sample("north", passed=True, at=102)
        ledger.discharge("north", 2, at=102)
        self.assertEqual(ledger.volume("north"), 0)

    def test_concurrent_requests_share_the_same_quota(self):
        ledger = self.ledger
        for pond in ("north", "south"):
            ledger.inflow(pond, 10, at=100)
            ledger.record_sample(pond, passed=True, at=100)

        def discharge(pond):
            try:
                ledger.discharge(pond, 8, at=100)
            except RequestRejected as rejection:
                return rejection.reasons
            return ()

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(discharge, ("north", "south")))
        self.assertCountEqual(results, [(), ("discharge_limit_exceeded",)])
        self.assertEqual(ledger.period_totals(100).controlled, 8)
        self.assertEqual(ledger.volume("north") + ledger.volume("south"), 12)

    def test_last_event_at_tracks_commits_without_touching_history(self):
        ledger = self.ledger
        self.assertEqual(ledger.last_event_at, -1)
        ledger.inflow("north", 5, at=105)
        self.assertEqual(ledger.last_event_at, 105)
        ledger.transfer("north", "south", 2, at=105)
        self.assertEqual(ledger.last_event_at, 105)
        # A rejected request does not advance the watermark.
        with self.assertRaises(RequestRejected):
            ledger.inflow("north", 1, at=104)
        self.assertEqual(ledger.last_event_at, 105)
        ledger.inflow("north", 1, at=106)
        self.assertEqual(ledger.last_event_at, 106)
        # The full snapshot remains available through the public history query.
        self.assertEqual(len(ledger.history()), 3)


if __name__ == "__main__":
    unittest.main()
