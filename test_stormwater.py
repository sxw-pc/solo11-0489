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


class SourceLimitAcceptanceTests(unittest.TestCase):
    """End-to-end acceptance narratives from the task brief."""

    def make_ledger(self, **overrides):
        config = dict(
            capacities={"A": 100, "B": 100, "C": 100, "D": 100},
            period_origin=0,
            period_seconds=86400,
            discharge_limit=20,          # facility shared period quota
            sample_max_age_seconds=10**9,
            source_limits=True,
            restricted_discharge_limit=5,  # per-request restricted cap
        )
        config.update(overrides)
        return FacilityLedger(**config)

    def test_converging_pumps_joint_bound_first_discharge_keeps_residuals(self):
        ledger = self.make_ledger()
        # A receives 5 restricted + 5 normal as two whole inflow batches.
        ledger.inflow("A", 5, at=0, restricted=True)
        ledger.inflow("A", 5, at=1)
        ledger.transfer("A", "B", 5, at=2)
        ledger.transfer("A", "C", 5, at=3)

        # While the branches are separate, B and C each *could* hold all 5
        # restricted liters when queried on their own...
        self.assertEqual(ledger.source_upper_bound("B", 5), 5)
        self.assertEqual(ledger.source_upper_bound("C", 5), 5)

        # ...but the two extremes cannot hold together: A only had 5 R.
        ledger.transfer("B", "D", 5, at=4)
        ledger.transfer("C", "D", 5, at=5)
        self.assertEqual(ledger.volume("D"), 10)
        self.assertEqual(ledger.source_upper_bound("D", 10), 5)

        # The bound query is strictly read-only.
        history_before = ledger.history()
        volumes_before = {p: ledger.volume(p) for p in ("A", "B", "C", "D")}
        self.assertEqual(ledger.source_upper_bound("D", 10), 5)
        self.assertEqual(ledger.history(), history_before)
        self.assertEqual(
            {p: ledger.volume(p) for p in volumes_before}, volumes_before
        )

        # D is sampled合格; the 10-liter batch's worst case (5 R) exactly
        # meets the single-batch cap of 5.
        ledger.record_sample("D", passed=True, at=10)
        self.assertEqual(ledger.source_upper_bound("D", 8), 5)
        ledger.discharge("D", 8, at=11)

        # D has 2 liters left; the shared period quota is debited by the
        # actual total discharge only (8), never by the source upper bound.
        self.assertEqual(ledger.volume("D"), 2)
        totals = ledger.period_totals(11)
        self.assertEqual(
            (totals.controlled, totals.remaining, totals.overflow), (8, 12, 0)
        )

        # The first discharge's source share was never measured, so the two
        # residual liters may still contain anywhere from 0 to 2 restricted.
        self.assertEqual(ledger.source_upper_bound("D", 2), 2)

        # 3 NEW restricted liters are stored in A and pumped into D.
        ledger.inflow("A", 3, at=12, restricted=True)
        ledger.transfer("A", "D", 3, at=13)
        ledger.record_sample("D", passed=True, at=14)  # transfer voided sample
        self.assertEqual(ledger.volume("D"), 5)

        # Worst case for emptying D: up to 2 old residual R + 3 new R = 5.
        # Treating the first permission as "5 R already discharged" would
        # wrongly yield 3 here.
        self.assertEqual(ledger.source_upper_bound("D", 5), 5)

        # Boundary equality with the cap is allowed; the emptying discharge
        # goes through and the period cumulative controlled volume is 13.
        ledger.discharge("D", 5, at=15)
        totals = ledger.period_totals(15)
        self.assertEqual((totals.controlled, totals.remaining), (13, 7))
        self.assertEqual(ledger.volume("D"), 0)

    def test_overflowed_restricted_inflow_does_not_enter_pond_bound(self):
        ledger = FacilityLedger(
            {"P": 10},
            period_origin=0,
            period_seconds=86400,
            discharge_limit=50,
            sample_max_age_seconds=10**9,
            source_limits=True,
            restricted_discharge_limit=5,
        )
        # Pond is filled to capacity with ordinary water first.
        ledger.inflow("P", 10, at=0)
        ledger.record_sample("P", passed=True, at=1)

        # A restricted batch arrives into a full pond: all 5 liters overflow.
        inflow = ledger.inflow("P", 5, at=2, restricted=True)
        self.assertEqual((inflow.stored, inflow.overflow), (0, 5))
        self.assertEqual(ledger.volume("P"), 10)
        self.assertEqual(ledger.period_totals(2).overflow, 5)

        # The inflow invalidates the previous sample under the existing rule.
        with self.assertRaises(RequestRejected) as caught:
            ledger.discharge("P", 1, at=3)
        self.assertEqual(caught.exception.reasons, ("sample_required",))
        self.assertEqual(ledger.volume("P"), 10)
        self.assertEqual(ledger.period_totals(3).controlled, 0)

        ledger.record_sample("P", passed=True, at=4)
        # The spilled restricted water is not in any pond; the bound reflects
        # only the 10 ordinary liters still in P.
        self.assertEqual(ledger.source_upper_bound("P", 10), 0)
        self.assertEqual(ledger.source_upper_bound("P", 1), 0)

        ledger.discharge("P", 10, at=5)
        totals = ledger.period_totals(5)
        self.assertEqual((totals.controlled, totals.overflow), (10, 5))

    def test_partial_overflow_keeps_only_stored_restricted_share(self):
        ledger = FacilityLedger(
            {"P": 10},
            period_origin=0,
            period_seconds=86400,
            discharge_limit=50,
            sample_max_age_seconds=10**9,
            source_limits=True,
            restricted_discharge_limit=10,
        )
        ledger.inflow("P", 6, at=0)  # 6 ordinary liters, 4 free capacity
        inflow = ledger.inflow("P", 5, at=1, restricted=True)
        self.assertEqual((inflow.stored, inflow.overflow), (4, 1))
        self.assertEqual(ledger.volume("P"), 10)
        self.assertEqual(ledger.period_totals(1).overflow, 1)
        # Exactly the 4 stored restricted liters are in the pond; emptying
        # all 10 can carry at most those 4.
        self.assertEqual(ledger.source_upper_bound("P", 10), 4)

    def test_discharge_rejudges_source_bound_at_submission_time(self):
        ledger = FacilityLedger(
            {"A": 50},
            period_origin=0,
            period_seconds=86400,
            discharge_limit=100,
            sample_max_age_seconds=10**9,
            source_limits=True,
            restricted_discharge_limit=2,
        )
        ledger.inflow("A", 5, at=0)  # ordinary water only
        ledger.record_sample("A", passed=True, at=0)
        # The advisory query is favorable at query time...
        self.assertEqual(ledger.source_upper_bound("A", 5), 0)
        # ...but new restricted water arrives before the discharge is submitted.
        ledger.inflow("A", 5, at=1, restricted=True)
        ledger.record_sample("A", passed=True, at=2)
        with self.assertRaises(RequestRejected) as caught:
            ledger.discharge("A", 5, at=3)
        self.assertEqual(caught.exception.reasons, ("restricted_limit_exceeded",))
        self.assertEqual(ledger.volume("A"), 10)
        self.assertEqual(ledger.period_totals(3).controlled, 0)


class MeterPlacementTests(unittest.TestCase):
    """One meter on one pipeline segment changes which pond may be released."""

    CAP = 2

    def build_meter_ledger(self, first_reading=None, second_reading=None):
        ledger = FacilityLedger(
            {"A": 20, "B": 20, "C": 20},
            period_origin=0,
            period_seconds=86400,
            discharge_limit=100,
            sample_max_age_seconds=10**9,
            source_limits=True,
            restricted_discharge_limit=self.CAP,
        )
        ledger.inflow("A", 5, at=0, restricted=True)   # 5 R
        ledger.inflow("A", 5, at=1)                    # 5 ordinary
        first_transfer = ledger.transfer("A", "B", 5, at=2)  # segment 1: A->B
        ledger.inflow("B", 5, at=3)                    # B gets 5 ordinary
        second_transfer = ledger.transfer("B", "C", 5, at=4)  # segment 2: B->C
        ledger.record_sample("A", passed=True, at=5)
        ledger.record_sample("C", passed=True, at=5)
        # Each acceptance run submits only the reading from its chosen meter.
        if first_reading is not None:
            ledger.record_transfer_reading(first_transfer, first_reading, at=6)
        if second_reading is not None:
            ledger.record_transfer_reading(second_transfer, second_reading, at=6)
        return ledger, first_transfer, second_transfer

    def test_first_segment_meter_reading_3_releases_A_blocks_C(self):
        ledger, _, _ = self.build_meter_ledger(first_reading=3)
        # Upstream reading pins what A kept: A sent 3 R of its 5, so the
        # 5 liters left in A are 2 R + 3 ordinary -> bound 2 (== cap).
        self.assertEqual(ledger.source_upper_bound("A", 5), 2)
        # C received an unknown mix from B's 3 R + 7 ordinary; its 5 liters
        # can contain up to 3 R.
        self.assertEqual(ledger.source_upper_bound("C", 5), 3)

        ledger.discharge("A", 5, at=7)  # bound 2 <= cap 2 -> release A
        self.assertEqual(ledger.volume("A"), 0)
        self.assertEqual(ledger.period_totals(7).controlled, 5)

        history_before = ledger.history()
        with self.assertRaises(RequestRejected) as caught:
            ledger.discharge("C", 5, at=7)  # worst case 3 > cap 2 -> block C
        self.assertEqual(caught.exception.reasons, ("restricted_limit_exceeded",))
        self.assertEqual(ledger.history(), history_before)
        self.assertEqual(ledger.volume("C"), 5)
        self.assertEqual(ledger.period_totals(7).controlled, 5)

    def test_second_segment_meter_reading_0_releases_C_blocks_A(self):
        ledger, _, _ = self.build_meter_ledger(second_reading=0)
        # The terminal-segment reading says C actually received 0 R.
        self.assertEqual(ledger.source_upper_bound("C", 5), 0)
        # The upstream A->B transfer is unmeasured in this acceptance run,
        # so A's retained 5 liters may still be all 5 R.
        self.assertEqual(ledger.source_upper_bound("A", 5), 5)

        ledger.discharge("C", 5, at=7)  # bound 0 <= cap 2 -> release C
        self.assertEqual(ledger.volume("C"), 0)
        self.assertEqual(ledger.period_totals(7).controlled, 5)

        with self.assertRaises(RequestRejected) as caught:
            ledger.discharge("A", 5, at=7)  # bound 5 > cap 2 -> block A
        self.assertEqual(caught.exception.reasons, ("restricted_limit_exceeded",))
        self.assertEqual(ledger.volume("A"), 5)
        self.assertEqual(ledger.period_totals(7).controlled, 5)

    def test_conflicting_reading_on_measured_transfer_is_rejected(self):
        ledger, _first, second_transfer = self.build_meter_ledger(second_reading=0)
        history_before = ledger.history()
        with self.assertRaises(RequestRejected) as caught:
            ledger.record_transfer_reading(second_transfer, 1, at=8)
        self.assertEqual(caught.exception.reasons, ("reading_already_recorded",))
        # Rejection changes neither history nor any queryable state.
        self.assertEqual(ledger.history(), history_before)
        self.assertEqual(ledger.source_upper_bound("C", 5), 0)
        self.assertEqual(ledger.volume("C"), 5)

        # C is still releasable under the original evidence and consumes
        # the shared period quota normally.
        ledger.discharge("C", 5, at=9)
        totals = ledger.period_totals(9)
        self.assertEqual((totals.controlled, totals.remaining), (5, 95))
        self.assertEqual(ledger.volume("C"), 0)

    def test_both_readings_together_are_one_coherent_allocation(self):
        # The two meter readings can originate from the same real allocation:
        # A->B carries 3 R + 2 N; B then holds 3 R + 7 N; B->C carries
        # 0 R + 5 N; B keeps 3 R + 2 N; A keeps 2 R + 3 N.
        ledger, first_transfer, second_transfer = self.build_meter_ledger()
        ledger.record_transfer_reading(first_transfer, 3, at=6)
        reading = ledger.record_transfer_reading(second_transfer, 0, at=6)
        self.assertEqual(reading.kind, "source_reading")
        self.assertEqual(reading.liters, 0)
        self.assertEqual(reading.ref, second_transfer.seq)
        self.assertEqual(ledger.source_upper_bound("A", 5), 2)
        self.assertEqual(ledger.source_upper_bound("B", 5), 3)
        self.assertEqual(ledger.source_upper_bound("C", 5), 0)

    def test_reading_incompatible_with_other_evidence_is_rejected(self):
        ledger, _first, second_transfer = self.build_meter_ledger(first_reading=3)
        history_before = ledger.history()
        # With A->B fixed at 3 R, B holds only 3 R total; a B->C reading of
        # 4 R is incompatible with the recorded volumes.
        with self.assertRaises(RequestRejected) as caught:
            ledger.record_transfer_reading(second_transfer, 4, at=6)
        self.assertEqual(caught.exception.reasons, ("reading_incompatible",))
        self.assertEqual(ledger.history(), history_before)
        self.assertEqual(ledger.source_upper_bound("C", 5), 3)

        # A feasible reading narrows the range as expected.
        ledger.record_transfer_reading(second_transfer, 3, at=7)
        self.assertEqual(ledger.source_upper_bound("C", 5), 3)

        # Out-of-range and malformed readings are refused too.
        fresh, _f, transfer = self.build_meter_ledger()
        with self.assertRaises(RequestRejected) as caught:
            fresh.record_transfer_reading(transfer, 6, at=6)
        self.assertEqual(caught.exception.reasons, ("reading_incompatible",))
        with self.assertRaises(ValueError):
            fresh.record_transfer_reading(transfer, -1, at=6)
        with self.assertRaises(ValueError):
            fresh.record_transfer_reading(transfer, True, at=6)
        with self.assertRaises(ValueError):
            fresh.record_transfer_reading("not-a-transfer-ref", 0, at=6)


class TransferIdentityAndOptInTests(unittest.TestCase):
    def test_two_transfers_in_one_second_are_separately_identifiable(self):
        ledger = FacilityLedger(
            {"A": 10, "B": 10, "C": 10},
            period_origin=0,
            period_seconds=86400,
            discharge_limit=100,
            sample_max_age_seconds=10**9,
            source_limits=True,
            restricted_discharge_limit=10,
        )
        ledger.inflow("A", 5, at=0, restricted=True)
        ledger.inflow("A", 5, at=1)
        to_b = ledger.transfer("A", "B", 5, at=10)
        to_c = ledger.transfer("A", "C", 5, at=10)
        self.assertEqual(to_b.at, to_c.at)
        self.assertNotEqual(to_b.seq, to_c.seq)

        # First reference via the returned Event, second via its sequence id.
        ledger.record_transfer_reading(to_b, 5, at=11)
        ledger.record_transfer_reading(to_c.seq, 0, at=11)
        self.assertEqual(ledger.source_upper_bound("B", 5), 5)
        self.assertEqual(ledger.source_upper_bound("C", 5), 0)

        readings = [e for e in ledger.history() if e.kind == "source_reading"]
        self.assertEqual([r.ref for r in readings], [to_b.seq, to_c.seq])

        with self.assertRaises(ValueError):
            ledger.record_transfer_reading(9999, 0, at=12)

    def test_disabled_ledger_keeps_original_interface_and_behavior(self):
        ledger = FacilityLedger(
            {"north": 20, "south": 10},
            period_origin=100,
            period_seconds=60,
            discharge_limit=12,
            sample_max_age_seconds=10,
        )
        ledger.inflow("north", 20, at=100)
        ledger.record_sample("north", passed=True, at=100)
        ledger.discharge("north", 5, at=100)
        self.assertEqual(ledger.volume("north"), 15)
        self.assertEqual(ledger.period_totals(100).controlled, 5)

        with self.assertRaises(RequestRejected) as caught:
            ledger.source_upper_bound("north", 1)
        self.assertEqual(caught.exception.reasons, ("source_limits_disabled",))
        with self.assertRaises(RequestRejected) as caught:
            ledger.inflow("north", 1, at=101, restricted=True)
        self.assertEqual(caught.exception.reasons, ("source_limits_disabled",))

        # The capability can be switched on later with the same cap config.
        ledger.enable_source_limits(restricted_discharge_limit=2)
        self.assertTrue(ledger.source_limits_enabled)
        ledger.inflow("south", 3, at=101, restricted=True)
        self.assertEqual(ledger.source_upper_bound("south", 3), 3)

    def test_enabling_requires_a_cap_and_alias_query_works(self):
        with self.assertRaises(ValueError):
            FacilityLedger(
                {"A": 10}, period_seconds=60, discharge_limit=10,
                sample_max_age_seconds=10, source_limits=True,
            )
        ledger = FacilityLedger(
            {"A": 10}, period_seconds=60, discharge_limit=10,
            sample_max_age_seconds=10, source_limits=True,
            restricted_discharge_limit=1,
        )
        ledger.inflow("A", 4, at=0, restricted=True)
        # Descriptive alias of the read-only query returns the same bound.
        self.assertEqual(ledger.restricted_upper_bound("A", 4), 4)


if __name__ == "__main__":
    unittest.main()
