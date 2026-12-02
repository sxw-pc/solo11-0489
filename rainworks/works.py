"""Public facility operations joining raw water, process equipment and customer custody."""

from dataclasses import dataclass
from functools import wraps
from inspect import signature
from threading import RLock

from .assets import AssetBook
from .errors import OperationRejected, moment, positive
from .quality import QualityBook
from .rain import (
    RainBook,
    RainCommitmentView,
    RainForecast,
    RainInflow,
    RainPlan,
    RainShift,
    RainVerification,
    PlannedUsage,
    evaluate_rain_plan,
    normalize_package,
    plan_rain_protection,
)
from .reuse import ReuseBook
from .treatment import TreatmentBook


@dataclass(frozen=True)
class Action:
    sequence: int
    kind: str
    at: int
    inputs: tuple


def action(method):
    call_signature = signature(method)

    @wraps(method)
    def call(self, *args, **kwargs):
        bound = call_signature.bind(self, *args, **kwargs)
        bound.apply_defaults()
        at = moment(bound.arguments["at"])
        with self._lock:
            raw_history = self._ledger.history()
            floor = max(self._last_at, raw_history[-1].at if raw_history else 0)
            if at < floor:
                raise OperationRejected("out_of_order")
            result = method(self, *args, **kwargs)
            self._last_at = at
            self._actions.append(Action(len(self._actions)+1, method.__name__, at,
                tuple((key, value) for key, value in bound.arguments.items()
                      if key not in {"self", "at"})))
            return result

    return call


class StormwaterWorks:
    """One shared instance per facility; all treatment and reuse mutations use its lock.

    Raw inflow, internal transfer and controlled outfall release retain the original
    FacilityLedger API. Processing is an internal movement, so it never consumes the
    controlled outfall quota or counts as a new external inflow.
    """

    def __init__(self, ledger, *, quality_max_age_seconds=3600):
        self._ledger = ledger
        self._assets = AssetBook()
        self._treatment = TreatmentBook()
        self._quality = QualityBook(quality_max_age_seconds)
        self._reuse = ReuseBook()
        self._rain = RainBook()
        self._last_at = 0
        self._actions = []
        self._lock = RLock()

    @action
    def register_train(self, train_id, batch_capacity, filter_capacity, *, at):
        return self._assets.register(train_id, batch_capacity, filter_capacity)

    @action
    def begin_treatment(self, job_id, train_id, pond, liters, *, at):
        positive(liters, "liters")
        self._treatment.check_new(job_id)
        self._assets.check_start(train_id, liters)
        rain_key = self._rain.guard_start(
            self._rain.active, train_id, liters, at, pond=pond,
            train=self._assets.get(train_id),
        )
        self._ledger.withdraw_for_treatment(pond, liters, at=at)
        self._assets.start(train_id, job_id, liters)
        order = self._treatment.begin(job_id, train_id, "pond", pond, liters, at)
        if rain_key is not None:
            self._rain.mark_started(self._rain.active, rain_key, job_id, at)
        return order

    @action
    def begin_reprocessing(self, job_id, train_id, return_id, liters, *, at):
        positive(liters, "liters")
        self._treatment.check_new(job_id)
        self._assets.check_start(train_id, liters)
        rain_key = self._rain.guard_start(
            self._rain.active, train_id, liters, at, pond=None,
            train=self._assets.get(train_id),
        )
        self._reuse.check_reprocess(return_id, liters)
        self._reuse.reprocess(return_id, liters)
        self._assets.start(train_id, job_id, liters)
        order = self._treatment.begin(job_id, train_id, "return", return_id, liters, at)
        if rain_key is not None:
            self._rain.mark_started(self._rain.active, rain_key, job_id, at)
        return order

    @action
    def finish_treatment(self, job_id, batch_id, output_liters, *, at):
        order = self._treatment.check_finish(job_id, batch_id, output_liters, at)
        self._assets.complete(order.train_id, job_id)
        batch = self._treatment.finish(job_id, batch_id, output_liters, at)
        self._rain.mark_job(job_id, "completed", at)
        return batch

    @action
    def abort_treatment(self, job_id, *, at):
        order = self._treatment.running(job_id)
        self._assets.complete(order.train_id, job_id, aborted=True)
        aborted = self._treatment.abort(job_id, at)
        self._rain.mark_job(job_id, "aborted", at)
        return aborted

    @action
    def isolate_train(self, train_id, reason, *, at):
        return self._assets.isolate(train_id, reason)

    @action
    def service_train(self, train_id, reference, *, at):
        return self._assets.service(train_id, reference)

    @action
    def record_quality(self, sample_id, batch_id, turbidity, bacteria, *, at):
        self._treatment.batches[batch_id]
        sample = self._quality.record(sample_id, batch_id, at, turbidity, bacteria)
        if not sample.permits("irrigation"):
            self._reuse.recall(batch_id, "analytical_failure", at)
        return sample

    @action
    def hold_product(self, batch_id, reason, *, at):
        self._treatment.batches[batch_id]
        hold = self._quality.hold(batch_id, at, reason)
        self._reuse.recall(batch_id, reason, at)
        return hold

    @action
    def clear_product_hold(self, batch_id, *, at):
        return self._quality.clear(batch_id, at)

    @action
    def request_water(self, demand_id, customer, purpose, liters, due_at, *, at):
        moment(due_at)
        if due_at < at:
            raise OperationRejected("deadline_already_passed")
        return self._reuse.request(demand_id, customer, purpose, liters, due_at)

    @action
    def allocate_water(self, allocation_id, demand_id, batch_id, liters, *, at):
        batch = self._treatment.batches[batch_id]
        demand = self._reuse.open_demand(demand_id)
        self._quality.check(batch_id, demand.purpose, at)
        return self._reuse.allocate(allocation_id, demand_id, batch_id, liters, batch.liters)

    @action
    def ship_water(self, shipment_id, allocation_id, liters, *, at):
        allocation = self._reuse.allocations[allocation_id]
        demand = self._reuse.open_demand(allocation.demand_id)
        sample = self._quality.check(allocation.batch_id, demand.purpose, at)
        return self._reuse.ship(shipment_id, allocation_id, liters, at, sample.id)

    @action
    def release_allocation(self, allocation_id, *, at):
        return self._reuse.release(allocation_id)

    @action
    def cancel_request(self, demand_id, *, at):
        return self._reuse.cancel(demand_id)

    @action
    def record_consumption(self, shipment_id, liters, *, at):
        return self._reuse.consume(shipment_id, liters)

    @action
    def receive_return(self, return_id, shipment_id, liters, *, at):
        return self._reuse.receive(return_id, shipment_id, liters, at)

    @action
    def acknowledge_recall(self, shipment_id, customer, *, at):
        return self._reuse.acknowledge(shipment_id, customer, at)

    @action
    def close_recall(self, shipment_id, *, at, exposure_reference=None):
        return self._reuse.close_recall(shipment_id, at, exposure_reference)

    def _rain_snapshots(self, forecasts, shifts):
        ponds = {item.pond for forecast in forecasts for item in forecast.inflows}
        ponds.update(pond for shift in shifts for pond in shift.ponds)
        capacities = {pond: self._ledger.capacity(pond) for pond in ponds}
        volumes = {pond: self._ledger.volume(pond) for pond in ponds}
        trains = {}
        for shift in shifts:
            if shift.train_id not in trains:
                try:
                    trains[shift.train_id] = self._assets.get(shift.train_id)
                except KeyError:
                    raise OperationRejected("rain_unknown_train", shift.train_id)
        return capacities, volumes, trains

    @action
    def commit_rain_protection(self, commitment_id, forecasts, shifts, zone_at, *,
                               at, plan=None):
        """Submit mutually exclusive rain forecasts and allowed extraction shifts.

        Confirmation proves (by exhaustive scheduling over every branch) that a
        common pre-zone decision plus branch-specific post-zone shifts can store
        every forecast inflow with zero overflow, respecting pond stocks, train
        state, batch limits, overlapping windows and remaining filter life.
        No water is moved and no work order is created here; dispatch still uses
        ``begin_treatment`` / ``begin_reprocessing``.  Only one active commitment
        is supported per station.  ``plan`` optionally supplies a previously
        proven ``RainPlan`` (the default deterministic deferral plan is used
        otherwise); it is re-validated against the live ledgers.
        """
        zone_at, fc, sh = normalize_package(forecasts, shifts, zone_at)
        if at > min(shift.start for shift in sh):
            raise OperationRejected("rain_commitment_after_first_shift_start")
        capacities, volumes, trains = self._rain_snapshots(fc, sh)
        if plan is None:
            plan = plan_rain_protection(zone_at, fc, sh, capacities=capacities,
                                        volumes=volumes, trains=trains)
        else:
            reasons = evaluate_rain_plan(plan, zone_at, fc, sh, capacities=capacities,
                                          volumes=volumes, trains=trains)
            if reasons:
                raise OperationRejected(*reasons)
        state = self._rain.open(commitment_id=commitment_id, submitted_at=at,
                                zone_at=zone_at, forecasts=fc, shifts=sh, plan=plan)
        return self._rain.view(state)

    @action
    def register_rain_zone(self, branch_id, *, at):
        """Record the moment the actual rain zone is determined and select a branch.

        Pre-zone common shifts must already be real work orders (their water
        withdrawal, filter consumption and job identity are retained); from this
        point only the selected branch's remaining shifts are binding.
        """
        state = self._rain.require_active()
        capacities, volumes, trains = self._rain_snapshots(state.forecasts, state.shifts)
        self._rain.register_zone(state, branch_id, at, capacities=capacities,
                                 volumes=volumes, trains=trains)
        return self._rain.view(state)

    def rain_commitment(self):
        with self._lock:
            return self._rain.view(self._rain.active) if self._rain.active is not None else None

    def verify_rain_commitment(self, *, at=None):
        """Reconcile the commitment with real inflow events and completed orders."""
        if at is not None:
            moment(at)
        with self._lock:
            state = self._rain.require_active()
            return self._rain.verify(state, self._ledger, self._treatment, at=at)

    @action
    def close_rain_commitment(self, *, at):
        """Retire the single active commitment after reconciliation.

        The recorded actions, work orders, withdrawals and inflow events stay
        in their ledgers; closing only releases the one-commitment slot so the
        station can accept a later forecast package.
        """
        state = self._rain.require_active()
        state.stage = "closed"
        self._rain.active = None
        return self._rain.view(state)

    # Descriptive aliases for the same callable surface.
    commit_rain = commit_rain_protection
    commit_rain_plan = commit_rain_protection
    create_rain_commitment = commit_rain_protection
    submit_rain_forecast = commit_rain_protection
    reserve_rain_capacity = commit_rain_protection
    confirm_rain_zone = register_rain_zone
    check_rain_commitment = verify_rain_commitment
    reconcile_rain_commitment = verify_rain_commitment
    active_rain_commitment = rain_commitment

    def train(self, train_id):
        with self._lock:
            return self._assets.get(train_id)

    def work_order(self, job_id):
        with self._lock:
            return self._treatment.orders[job_id]

    def product(self, batch_id, *, at):
        moment(at)
        with self._lock:
            batch = self._treatment.batches[batch_id]
            return {"batch": batch, "available_liters": self._reuse.available(batch_id, batch.liters),
                    "held": batch_id in self._quality.holds,
                    "latest_sample": self._quality.latest(batch_id, at)}

    def demand(self, demand_id, *, at):
        moment(at)
        with self._lock:
            return self._reuse.demand_status(demand_id, at)

    def shipment(self, shipment_id):
        with self._lock:
            return self._reuse.shipments[shipment_id]

    def recall(self, shipment_id):
        with self._lock:
            return self._reuse.recalls[shipment_id]

    def return_lot(self, return_id):
        with self._lock:
            return self._reuse.returns[return_id]

    def handover(self, *, at):
        moment(at)
        with self._lock:
            demands = tuple(self._reuse.demand_status(d.id, at) for d in self._reuse.demands.values())
            return {"open_demands": tuple(d for d in demands if d["reserved"] or d["uncovered"] and not d["cancelled"]),
                    "custody": self._reuse.custody_report(),
                    "running_jobs": tuple(x for x in self._treatment.orders.values() if x.status == "running"),
                    "held_products": tuple(self._quality.holds.values()),
                    "unprocessed_returns": tuple(x for x in self._reuse.returns.values() if x.processed < x.liters)}

    def history(self):
        with self._lock:
            return tuple(self._actions)

    def water_balance(self):
        with self._lock:
            raw = self._ledger.water_totals()
            total_inflow = raw["inflow"]
            shipped = sum(s.liters for s in self._reuse.shipments.values())
            totals = {
                "inflow": total_inflow,
                "raw_storage": raw["raw_storage"],
                "product_storage": sum(b.liters for b in self._treatment.batches.values()) - shipped,
                "customer_custody": sum(s.custody for s in self._reuse.shipments.values()),
                "consumed": sum(s.consumed for s in self._reuse.shipments.values()),
                "return_storage": sum(r.liters-r.processed for r in self._reuse.returns.values()),
                "controlled_outfall": raw["controlled_outfall"],
                "overflow": raw["overflow"],
                **self._treatment.totals(),
            }
            totals["accounted"] = sum(value for key, value in totals.items() if key != "inflow")
            totals["difference"] = total_inflow - totals["accounted"]
            return totals
