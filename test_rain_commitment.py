"""Local acceptance tests for the rain-zone commitment (anti-overflow work).

Covers every scenario in the task brief:

* the impossible single pre-zone shift commit fails atomically;
* the deterministic station-default arrangement (defer until the zone is
  reported) and the operational room it leaves;
* commitment guards inside the ordinary ``begin_treatment`` /
  ``begin_reprocessing`` entries, evaluated before any water is deducted;
* the alternative early-A arrangement, including the original filter rule
  rejecting the return on the exhausted train;
* real dispatch through the original entry, idempotent duplicate dispatch,
  inflow reconciliation and water conservation;
* the same-second inflow-first convention, overlap / filter-life proofs and
  the no-commitment passthrough behaviour.
"""

import unittest

from stormwater import FacilityLedger
from rainworks import (
    StormwaterWorks,
    OperationRejected,
    RainForecast,
    RainInflow,
    RainPlan,
    RainShift,
    PlannedUsage,
    evaluate_rain_plan,
    plan_rain_protection,
)


ZONE_AT = 4
INFLOW_AT = 10


def two_forecasts():
    return [
        RainForecast("A", (RainInflow(INFLOW_AT, "A", 6),)),
        RainForecast("B", (RainInflow(INFLOW_AT, "B", 6),)),
    ]


def three_shifts():
    return [
        RainShift("X-early", "X", 2, 3, ("A", "B"), 6),
        RainShift("X-late", "X", 6, 7, ("A", "B"), 6),
        RainShift("Y-late", "Y", 6, 7, ("A", "B"), 6),
    ]


def build_station(*, with_return=False):
    """A/B are full 8L ponds (capacity 8); C feeds the customer-return chain."""
    raw = FacilityLedger(
        {"A": 8, "B": 8, "C": 100},
        period_seconds=100000, discharge_limit=1000, sample_max_age_seconds=3600,
    )
    raw.inflow("A", 8, at=0)
    raw.inflow("B", 8, at=0)
    raw.inflow("C", 20, at=0)
    works = StormwaterWorks(raw, quality_max_age_seconds=3600)
    works.register_train("X", 6, 6, at=0)
    works.register_train("Y", 6, 6, at=0)
    works.register_train("Z", 100, 100, at=0)
    if with_return:
        # A properly booked 6L customer return sitting in the reuse book.
        works.begin_treatment("z-prod-job", "Z", "C", 6, at=0)
        works.finish_treatment("z-prod-job", "z-product", 6, at=0)
        works.record_quality("z-sample", "z-product", 1, 1, at=0)
        works.request_water("z-demand", "customer", "irrigation", 6, 100, at=0)
        works.allocate_water("z-allocation", "z-demand", "z-product", 6, at=0)
        works.ship_water("z-shipment", "z-allocation", 6, at=0)
        works.receive_return("return-1", "z-shipment", 6, at=0)
    return raw, works


def early_arrangement_plan():
    """The alternative arrangement: common X@2 -> A, then Y@6 -> B for branch B."""
    return RainPlan(
        zone_at=ZONE_AT,
        common=(PlannedUsage("X-early", "X", 2, 3, "A", 6, branch_id=None,
                             package_index=0),),
        branch_plans={
            "A": (),
            "B": (PlannedUsage("Y-late", "Y", 6, 7, "B", 6, branch_id="B",
                                package_index=2),),
        },
    )


class ImpossibleCommitmentTests(unittest.TestCase):
    def test_single_pre_zone_shift_cannot_cover_both_branches_and_changes_nothing(self):
        raw = FacilityLedger({"A": 8, "B": 8}, period_seconds=1000,
                             discharge_limit=100, sample_max_age_seconds=3600)
        raw.inflow("A", 8, at=0)
        raw.inflow("B", 8, at=0)
        works = StormwaterWorks(raw)
        works.register_train("T", 6, 6, at=0)

        forecasts = [
            RainForecast("A", (RainInflow(10, "A", 6),)),
            RainForecast("B", (RainInflow(10, "B", 6),)),
        ]
        shifts = [RainShift("only-shift", "T", 2, 3, ("A", "B"), 6)]

        works_history_before = works.history()
        ledger_history_before = raw.history()
        train_before = works.train("T")

        with self.assertRaises(OperationRejected) as caught:
            works.commit_rain_protection("commit-1", forecasts, shifts, 4, at=1)
        self.assertIn("rain_forecast_unprotectable", caught.exception.reasons)

        # The promise was never created and no现场 action happened.
        self.assertIsNone(works.rain_commitment())
        self.assertEqual((raw.volume("A"), raw.volume("B")), (8, 8))
        train_after = works.train("T")
        self.assertEqual(train_after.used_liters, train_before.used_liters)
        self.assertEqual(train_after.used_liters, 0)
        self.assertIsNone(train_after.active_job)
        self.assertEqual(works.history(), works_history_before)
        self.assertEqual(raw.history(), ledger_history_before)
        self.assertEqual(len(works.history()), 1)  # only the train registration


class DefaultArrangementTests(unittest.TestCase):
    def test_default_plan_defers_everything_until_zone_and_prefers_x_late(self):
        raw, works = build_station()
        view = works.commit_rain_protection("commit-1", two_forecasts(),
                                            three_shifts(), ZONE_AT, at=1)
        self.assertEqual(view.stage, "awaiting_zone")
        self.assertEqual(view.plan.common, ())  # repeatable station default: wait

        plan_b = view.plan.branch_plans["B"]
        self.assertEqual(len(plan_b), 1)
        self.assertEqual((plan_b[0].shift_id, plan_b[0].train_id,
                          plan_b[0].pond, plan_b[0].liters),
                         ("X-late", "X", "B", 6))
        plan_a = view.plan.branch_plans["A"]
        self.assertEqual((plan_a[0].shift_id, plan_a[0].train_id,
                          plan_a[0].pond, plan_a[0].liters),
                         ("X-late", "X", "A", 6))

        # Confirmation only proves the plan; it records the commitment action
        # but no extraction, completion or asset-consuming operation.
        self.assertEqual((raw.volume("A"), raw.volume("B")), (8, 8))
        self.assertEqual(works.train("X").used_liters, 0)
        self.assertEqual(works.train("Y").used_liters, 0)
        self.assertEqual(
            {action.kind for action in works.history()},
            {"register_train", "commit_rain_protection"},
        )

        # At the zone second (t=4, before the t=6 shifts) neither pond moved.
        works.register_rain_zone("B", at=ZONE_AT)
        self.assertEqual((raw.volume("A"), raw.volume("B")), (8, 8))
        self.assertEqual(works.rain_commitment().branch_id, "B")

    def test_guard_blocks_return_on_committed_train_and_free_train_accepts(self):
        raw, works = build_station(with_return=True)
        works.commit_rain_protection("commit-1", two_forecasts(),
                                     three_shifts(), ZONE_AT, at=1)
        view = works.register_rain_zone("B", at=ZONE_AT)
        b_train = next(u.train_id for u in view.usages if u.branch_id == "B")
        self.assertEqual(b_train, "X")  # default arrangement uses X for B

        history_before = works.history()
        # The 6L customer return at t=5 tries to use the train reserved for B.
        with self.assertRaises(OperationRejected) as caught:
            works.begin_reprocessing("return-on-B-train", b_train, "return-1", 6, at=5)
        self.assertIn("rain_filter_life_reserved", caught.exception.reasons)

        # No water deducted, no work order, no action recorded, clock untouched.
        self.assertEqual(works.return_lot("return-1").processed, 0)
        with self.assertRaises(KeyError):
            works.work_order("return-on-B-train")
        self.assertEqual(works.train(b_train).used_liters, 0)
        self.assertIsNone(works.train(b_train).active_job)
        self.assertEqual(works.history(), history_before)

        # The other train (Y) has full life and no commitment: the same return
        # can be processed there, leaving X for the B anti-overflow shift.
        works.begin_reprocessing("return-on-Y", "Y", "return-1", 6, at=5)
        self.assertEqual(works.return_lot("return-1").processed, 6)
        self.assertEqual(works.train("Y").used_liters, 6)
        self.assertEqual(works.work_order("return-on-Y").status, "running")
        works.finish_treatment("return-on-Y", "return-product", 5, at=5)
        self.assertEqual(works.train("Y").active_job, None)
        # Filter life is consumed at start and never refunded by completion.
        self.assertEqual(works.train("Y").used_liters, 6)
        self.assertEqual(works.water_balance()["difference"], 0)

    def test_reprocessing_at_shift_time_cannot_claim_pond_reservation(self):
        raw, works = build_station(with_return=True)
        works.commit_rain_protection("commit-1", two_forecasts(),
                                     three_shifts(), ZONE_AT, at=1)
        works.register_rain_zone("B", at=ZONE_AT)
        # A return start at the exact committed shift second on X must not be
        # mistaken for the pond withdrawal and must be blocked by the reserve.
        with self.assertRaises(OperationRejected) as caught:
            works.begin_reprocessing("return-at-shift", "X", "return-1", 6, at=6)
        self.assertIn("rain_filter_life_reserved", caught.exception.reasons)
        self.assertEqual(works.return_lot("return-1").processed, 0)
        planned_usage = next(u for u in works.rain_commitment().usages
                              if u.key == "B:X-late")
        self.assertEqual(planned_usage.status, "planned")
        # The genuine pond dispatch at the same second still goes through.
        works.begin_treatment("rain-B-job", "X", "B", 6, at=6)
        usage = next(u for u in works.rain_commitment().usages
                     if u.key == "B:X-late")
        self.assertEqual((usage.status, usage.job_id), ("dispatched", "rain-B-job"))
        self.assertEqual(raw.volume("B"), 2)

    def test_committed_b_order_runs_through_original_entry_and_inflow_matches(self):
        raw, works = build_station()
        works.commit_rain_protection("commit-1", two_forecasts(),
                                     three_shifts(), ZONE_AT, at=1)
        works.register_rain_zone("B", at=ZONE_AT)

        order = works.begin_treatment("rain-B-job", "X", "B", 6, at=6)
        self.assertEqual(order.source_kind, "pond")
        self.assertEqual(order.source_id, "B")
        self.assertEqual(raw.volume("B"), 2)  # 8 - 6 really withdrawn
        self.assertEqual(works.train("X").used_liters, 6)
        self.assertEqual(works.train("X").active_job, "rain-B-job")
        usage = next(u for u in works.rain_commitment().usages
                     if u.key == "B:X-late")
        self.assertEqual((usage.status, usage.job_id), ("dispatched", "rain-B-job"))

        works.finish_treatment("rain-B-job", "rain-B-product", 6, at=7)
        self.assertEqual(works.train("X").active_job, None)
        usage = next(u for u in works.rain_commitment().usages
                     if u.key == "B:X-late")
        self.assertEqual(usage.status, "completed")

        # Re-dispatching the same job goes through the original duplicate guard:
        # no second withdrawal and no second filter deduction.
        withdrawals_before = [e for e in raw.history() if e.kind == "treatment_withdrawal"]
        with self.assertRaises(OperationRejected) as caught:
            works.begin_treatment("rain-B-job", "X", "B", 6, at=7)
        self.assertIn("work_order_exists", caught.exception.reasons)
        self.assertEqual(raw.volume("B"), 2)
        self.assertEqual(works.train("X").used_liters, 6)
        withdrawals_after = [e for e in raw.history() if e.kind == "treatment_withdrawal"]
        self.assertEqual(len(withdrawals_after), len(withdrawals_before), 1)

        # Real B inflow at t=10 is booked by the ordinary ledger entry.
        event = raw.inflow("B", 6, at=INFLOW_AT)
        self.assertEqual((event.liters, event.stored, event.overflow), (6, 6, 0))
        self.assertEqual((raw.volume("A"), raw.volume("B")), (8, 8))

        report = works.verify_rain_commitment(at=INFLOW_AT)
        self.assertTrue(report.fulfilled, report.reasons)
        self.assertEqual(report.reasons, ())
        check = report.inflow_checks[0]
        self.assertEqual((check.matched, check.stored, check.overflow), (True, 6, 0))
        self.assertTrue(all(c.work_order_status == "completed" and c.withdrawal_event
                            for c in report.usage_checks))
        self.assertEqual(works.rain_commitment().stage, "fulfilled")

        balance = works.water_balance()
        self.assertEqual(balance["difference"], 0)
        self.assertEqual(balance["overflow"], 0)
        # Treatment withdrawal is internal movement: it never touches the
        # facility controlled-outfall quota.
        totals = raw.period_totals(INFLOW_AT)
        self.assertEqual(totals.controlled, 0)
        self.assertEqual(totals.remaining, 1000)
        self.assertFalse(any(e.kind == "discharge" for e in raw.history()))

    def test_default_plan_also_delivers_the_A_branch(self):
        raw, works = build_station()
        works.commit_rain_protection("commit-1", two_forecasts(),
                                     three_shifts(), ZONE_AT, at=1)
        works.register_rain_zone("A", at=ZONE_AT)
        works.begin_treatment("rain-A-job", "X", "A", 6, at=6)
        works.finish_treatment("rain-A-job", "rain-A-product", 6, at=7)
        event = raw.inflow("A", 6, at=INFLOW_AT)
        self.assertEqual((event.stored, event.overflow), (6, 0))
        report = works.verify_rain_commitment(at=INFLOW_AT)
        self.assertTrue(report.fulfilled, report.reasons)
        self.assertEqual(works.water_balance()["difference"], 0)


class EarlyArrangementTests(unittest.TestCase):
    def test_early_A_job_survives_zone_and_both_return_attempts_use_their_rules(self):
        raw, works = build_station(with_return=True)
        plan = early_arrangement_plan()
        view = works.commit_rain_protection("commit-early", two_forecasts(),
                                            three_shifts(), ZONE_AT, at=1, plan=plan)
        self.assertEqual(view.plan.common[0].shift_id, "X-early")

        # Before the zone is reported the duty officer really takes 6L from A
        # on X's t=2 shift and completes it at t=3.
        works.begin_treatment("early-A-job", "X", "A", 6, at=2)
        works.finish_treatment("early-A-job", "early-A-product", 6, at=3)
        self.assertEqual(raw.volume("A"), 2)
        self.assertEqual(works.train("X").used_liters, 6)
        self.assertEqual(works.work_order("early-A-job").status, "completed")

        # Zone B at t=4 only decides the remaining shifts; the pre-zone job
        # identity, withdrawal and filter consumption are retained.
        view = works.register_rain_zone("B", at=ZONE_AT)
        common = next(u for u in view.usages if u.key == "common:X-early")
        self.assertEqual((common.status, common.job_id), ("completed", "early-A-job"))
        b_usage = next(u for u in view.usages if u.key == "B:Y-late")
        self.assertEqual(b_usage.status, "planned")

        history_before = works.history()
        # t=5 return to Y: Y's 6L media is reserved for the B shift -> commitment.
        with self.assertRaises(OperationRejected) as caught_y:
            works.begin_reprocessing("return-on-Y", "Y", "return-1", 6, at=5)
        self.assertIn("rain_filter_life_reserved", caught_y.exception.reasons)
        # t=5 return to X: X already spent its whole 6L life on the early A job,
        # so the ORIGINAL filter rule rejects it (not the commitment guard).
        with self.assertRaises(OperationRejected) as caught_x:
            works.begin_reprocessing("return-on-X", "X", "return-1", 6, at=5)
        self.assertIn("filter_service_required", caught_x.exception.reasons)
        self.assertFalse(any(r.startswith("rain_") for r in caught_x.exception.reasons))

        self.assertEqual(works.return_lot("return-1").processed, 0)
        for job_id in ("return-on-Y", "return-on-X"):
            with self.assertRaises(KeyError):
                works.work_order(job_id)
        self.assertEqual(works.history(), history_before)
        self.assertEqual(works.train("Y").used_liters, 0)
        self.assertEqual(works.train("X").used_liters, 6)

        # The promised B shift still runs on Y through the original entry.
        works.begin_treatment("rain-B-job", "Y", "B", 6, at=6)
        works.finish_treatment("rain-B-job", "rain-B-product", 6, at=7)
        event = raw.inflow("B", 6, at=INFLOW_AT)
        self.assertEqual((event.stored, event.overflow), (6, 0))
        report = works.verify_rain_commitment(at=INFLOW_AT)
        self.assertTrue(report.fulfilled, report.reasons)
        self.assertEqual(works.water_balance()["difference"], 0)


class PlannerRuleTests(unittest.TestCase):
    def test_same_second_inflow_is_booked_before_withdrawal(self):
        raw = FacilityLedger({"P": 8}, period_seconds=1000,
                             discharge_limit=100, sample_max_age_seconds=3600)
        raw.inflow("P", 8, at=0)
        works = StormwaterWorks(raw)
        works.register_train("T", 6, 6, at=0)
        forecasts = [RainForecast("F", (RainInflow(6, "P", 6),))]
        # Withdrawal and inflow both at t=6: inflow-first sees a full pond.
        tie_shift = [RainShift("tie", "T", 6, 7, ("P",), 6)]
        with self.assertRaises(OperationRejected):
            works.commit_rain_protection("c", forecasts, tie_shift, 4, at=1)
        self.assertEqual(raw.volume("P"), 8)
        self.assertEqual(works.train("T").used_liters, 0)

        # Moving the withdrawal one second earlier makes the promise provable.
        early_shift = [RainShift("early", "T", 5, 6, ("P",), 6)]
        view = works.commit_rain_protection("c2", forecasts, early_shift, 4, at=1)
        self.assertEqual(view.plan.branch_plans["F"][0].start, 5)

    def test_overlapping_shifts_and_double_spent_filter_are_rejected_by_proof(self):
        from rainworks.rain import _simulate, PlannedUsage as U

        class TrainState:
            def __init__(self):
                self.batch_capacity = 10
                self.filter_capacity = 10
                self.used_liters = 0
                self.active_job = None
                self.isolation = None

        trains = {"T": TrainState()}
        capacities = {"P": 20}
        volumes = {"P": 20}
        inflows = (RainInflow(10, "P", 10),)

        overlap = (
            U("s1", "T", 2, 5, "P", 10, branch_id="F", package_index=0),
            U("s2", "T", 4, 7, "P", 10, branch_id="F", package_index=1),
        )
        reasons = _simulate(overlap, inflows, capacities=capacities,
                            volumes=volumes, trains=trains)
        self.assertIn("rain_shift_overlap", reasons)
        self.assertIn("filter_service_required", reasons)

        double_media = (
            U("s1", "T", 2, 3, "P", 6, branch_id="F", package_index=0),
            U("s2", "T", 6, 7, "P", 6, branch_id="F", package_index=1),
        )
        trains["T"].batch_capacity = 6
        trains["T"].filter_capacity = 6
        reasons = _simulate(double_media, inflows, capacities={"P": 20},
                            volumes={"P": 20}, trains=trains)
        self.assertIn("filter_service_required", reasons)

    def test_supplied_plan_is_revalidated_and_default_planner_is_deterministic(self):
        raw, works = build_station()
        forecasts, shifts = two_forecasts(), three_shifts()
        capacities = {p: raw.capacity(p) for p in ("A", "B", "C")}
        volumes = {p: raw.volume(p) for p in capacities}
        trains = {s.train_id: works.train(s.train_id) for s in shifts}
        plan = plan_rain_protection(ZONE_AT, forecasts, shifts, capacities=capacities,
                                    volumes=volumes, trains=trains)
        self.assertEqual(evaluate_rain_plan(early_arrangement_plan(), ZONE_AT, forecasts,
                                            shifts, capacities=capacities,
                                            volumes=volumes, trains=trains), ())
        bad = RainPlan(zone_at=ZONE_AT, common=(),
                       branch_plans={"A": (), "B": ()})  # no usages at all
        reasons = evaluate_rain_plan(bad, ZONE_AT, forecasts, shifts,
                                     capacities=capacities, volumes=volumes, trains=trains)
        self.assertIn("rain_inflow_capacity_shortage", reasons)


class CommitmentLifecycleTests(unittest.TestCase):
    def test_station_without_commitment_keeps_original_entries(self):
        raw, works = build_station()
        self.assertIsNone(works.rain_commitment())
        order = works.begin_treatment("plain-job", "X", "A", 6, at=1)
        self.assertEqual(order.status, "running")
        works.finish_treatment("plain-job", "plain-product", 5, at=2)
        self.assertEqual(raw.volume("A"), 2)
        with self.assertRaises(OperationRejected) as caught:
            works.verify_rain_commitment(at=2)
        self.assertIn("rain_commitment_not_found", caught.exception.reasons)
        with self.assertRaises(OperationRejected) as caught_zone:
            works.register_rain_zone("A", at=2)
        self.assertIn("rain_commitment_not_found", caught_zone.exception.reasons)

    def test_every_inflow_in_one_forecast_is_stored_in_sequence(self):
        # One full 12L pond, two 5L arrivals; two 5L shifts on a train whose
        # batch and filter life are both exactly 5 per shift / 10 total.
        raw = FacilityLedger({"P": 12}, period_seconds=1000,
                             discharge_limit=100, sample_max_age_seconds=3600)
        raw.inflow("P", 12, at=0)
        works = StormwaterWorks(raw)
        works.register_train("T", 5, 10, at=0)
        forecasts = [RainForecast("F", (
            RainInflow(10, "P", 5), RainInflow(20, "P", 5),
        ))]
        shifts = [
            RainShift("s1", "T", 2, 3, ("P",), 5),   # pre-zone common
            RainShift("s2", "T", 6, 7, ("P",), 5),   # post-zone
        ]
        view = works.commit_rain_protection("c", forecasts, shifts, 4, at=1)
        self.assertEqual([(u.shift_id, u.liters) for u in view.plan.common],
                         [("s1", 5)])
        self.assertEqual([(u.shift_id, u.liters) for u in view.plan.branch_plans["F"]],
                         [("s2", 5)])
        # Execute both real shifts and both arrivals; nothing may overflow.
        works.begin_treatment("j1", "T", "P", 5, at=2)
        works.finish_treatment("j1", "p1", 5, at=3)
        works.register_rain_zone("F", at=4)
        works.begin_treatment("j2", "T", "P", 5, at=6)
        works.finish_treatment("j2", "p2", 5, at=7)
        e1 = raw.inflow("P", 5, at=10)
        e2 = raw.inflow("P", 5, at=20)
        self.assertEqual((e1.stored, e1.overflow), (5, 0))
        self.assertEqual((e2.stored, e2.overflow), (5, 0))
        report = works.verify_rain_commitment(at=20)
        self.assertTrue(report.fulfilled, report.reasons)
        self.assertEqual(works.water_balance()["difference"], 0)

    def test_only_one_active_commitment_and_dict_inputs_with_alias(self):
        raw, works = build_station()
        works.commit_rain_protection("commit-1", two_forecasts(),
                                      three_shifts(), ZONE_AT, at=1)
        # The alias accepts plain mappings too.
        dict_forecasts = [
            {"id": "A", "inflows": [{"at": 10, "pond": "A", "liters": 6}]},
            {"id": "B", "inflows": [(10, "B", 6)]},
        ]
        dict_shifts = [
            {"id": "X-early", "train_id": "X", "start": 2, "end": 3,
             "ponds": ["A", "B"], "max_liters": 6},
            {"id": "X-late", "train_id": "X", "start": 6, "end": 7,
             "ponds": ["A", "B"], "max_liters": 6},
            {"id": "Y-late", "train_id": "Y", "start": 6, "end": 7,
             "ponds": ["A", "B"], "max_liters": 6},
        ]
        with self.assertRaises(OperationRejected) as caught:
            works.commit_rain("commit-2", dict_forecasts, dict_shifts, 4, at=2)
        self.assertIn("rain_commitment_exists", caught.exception.reasons)
        self.assertEqual(works.rain_commitment().id, "commit-1")

    def test_malformed_package_is_value_error(self):
        _raw, works = build_station()
        with self.assertRaises(ValueError):
            works.commit_rain_protection("c", [], three_shifts(), 4, at=1)
        with self.assertRaises(ValueError):
            works.commit_rain_protection("c", two_forecasts(), [], 4, at=1)

    def test_fulfilled_commitment_can_be_closed_and_slot_reused(self):
        raw, works = build_station()
        works.commit_rain_protection("commit-1", two_forecasts(),
                                     three_shifts(), ZONE_AT, at=1)
        works.register_rain_zone("B", at=ZONE_AT)
        works.begin_treatment("rain-B-job", "X", "B", 6, at=6)
        works.finish_treatment("rain-B-job", "rain-B-product", 6, at=7)
        raw.inflow("B", 6, at=INFLOW_AT)
        report = works.verify_rain_commitment(at=INFLOW_AT)
        self.assertTrue(report.fulfilled)
        works.close_rain_commitment(at=11)
        self.assertIsNone(works.rain_commitment())
        # The historical job and water accounts remain.
        self.assertEqual(works.work_order("rain-B-job").status, "completed")
        self.assertEqual(raw.volume("B"), 8)
        # A later forecast package on a future timeline can reuse the slot.
        works.register_train("W", 6, 6, at=12)
        future_forecasts = [
            RainForecast("A", (RainInflow(30, "A", 6),)),
            RainForecast("B", (RainInflow(30, "B", 6),)),
        ]
        future_shifts = [RainShift("W-shift", "W", 26, 27, ("A", "B"), 6)]
        view2 = works.commit_rain_protection("commit-2", future_forecasts,
                                              future_shifts, 20, at=13)
        self.assertEqual(view2.id, "commit-2")
        self.assertEqual(view2.plan.branch_plans["B"][0].train_id, "W")


if __name__ == "__main__":
    unittest.main()
