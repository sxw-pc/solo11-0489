"""Public facility operations joining raw water, process equipment and customer custody."""

from dataclasses import dataclass
from functools import wraps
from inspect import signature
from threading import RLock

from .assets import AssetBook
from .blending import BlendBook, CREDENTIAL_MODES
from .errors import OperationRejected, moment, positive
from .quality import QualityBook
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
        self._blends = BlendBook(quality_max_age_seconds)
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
        self._ledger.withdraw_for_treatment(pond, liters, at=at)
        self._assets.start(train_id, job_id, liters)
        return self._treatment.begin(job_id, train_id, "pond", pond, liters, at)

    @action
    def begin_reprocessing(self, job_id, train_id, return_id, liters, *, at):
        positive(liters, "liters")
        self._treatment.check_new(job_id)
        self._assets.check_start(train_id, liters)
        self._reuse.check_reprocess(return_id, liters)
        self._reuse.reprocess(return_id, liters)
        self._assets.start(train_id, job_id, liters)
        return self._treatment.begin(job_id, train_id, "return", return_id, liters, at)

    @action
    def finish_treatment(self, job_id, batch_id, output_liters, *, at):
        order = self._treatment.check_finish(job_id, batch_id, output_liters, at)
        self._assets.complete(order.train_id, job_id)
        return self._treatment.finish(job_id, batch_id, output_liters, at)

    @action
    def abort_treatment(self, job_id, *, at):
        order = self._treatment.running(job_id)
        self._assets.complete(order.train_id, job_id, aborted=True)
        return self._treatment.abort(job_id, at)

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
    def blend_water(self, blend_id, first_batch, first_liters, second_batch, second_liters, *, at):
        """Pump uncommitted water from two ordinary batches into one blend batch.

        Every check runs before any state change, so a rejected blend leaves both
        source balances, their commitments and the new batch id completely untouched.
        """
        positive(first_liters, "first_liters")
        positive(second_liters, "second_liters")
        sources = ((first_batch, first_liters), (second_batch, second_liters))
        if first_batch == second_batch:
            raise OperationRejected("blend_sources_must_differ")
        # The new id must be unique across every product batch before anything moves.
        if blend_id in self._treatment.batches:
            raise OperationRejected("batch_exists")
        for batch_id, liters in sources:
            batch = self._treatment.batches[batch_id]
            if batch.kind != "treatment":
                raise OperationRejected("blend_source_must_be_treatment_batch")
            if batch_id in self._quality.holds:
                raise OperationRejected("product_held")
            if liters > self._reuse.available(batch_id, batch.liters):
                raise OperationRejected("uncommitted_volume_exceeded")
        # All checks passed: only now move the water, keeping the whole action atomic.
        for batch_id, liters in sources:
            self._reuse.divert(batch_id, liters, self._treatment.batches[batch_id].liters)
        recipe = self._blends.register_blend(blend_id, sources, at)
        return self._treatment.register_blend(blend_id, recipe.liters, at)

    @action
    def register_blend_report(self, report_id, blend_id, sampled_at, rows, *, at, weighted=True):
        if blend_id not in self._blends.blends:
            raise KeyError(blend_id)
        return self._blends.register_report(report_id, blend_id, sampled_at, rows,
                                            weighted=weighted)

    @action
    def withdraw_blend_report(self, report_id, *, at):
        return self._blends.withdraw_report(report_id, at)

    def _release_evidence(self, batch_id, purpose, at, basis):
        """Resolve the evidence backing a release, rechecking quality every time.

        A direct container analysis, once it exists, always governs a blend: a
        blend report can neither bypass an expired/failing direct analysis nor
        stand in once direct evidence is registered. Holds are rechecked here as
        well, matching the ordinary QualityBook.check ordering.
        """
        if batch_id in self._quality.holds:
            raise OperationRejected("product_held")
        direct = self._quality.latest(batch_id, at)
        if direct is not None or batch_id not in self._blends.blends:
            if basis not in (None, "direct"):
                raise OperationRejected("direct_analysis_governs")
            return self._quality.check(batch_id, purpose, at), "direct"
        if basis not in CREDENTIAL_MODES:
            raise OperationRejected("blend_report_required")
        credential = self._blends.credential(batch_id, purpose, at, basis)
        return credential, basis

    @action
    def request_water(self, demand_id, customer, purpose, liters, due_at, *, at):
        moment(due_at)
        if due_at < at:
            raise OperationRejected("deadline_already_passed")
        return self._reuse.request(demand_id, customer, purpose, liters, due_at)

    @action
    def allocate_water(self, allocation_id, demand_id, batch_id, liters, *, at, basis=None):
        batch = self._treatment.batches[batch_id]
        demand = self._reuse.open_demand(demand_id)
        self._release_evidence(batch_id, demand.purpose, at, basis)
        return self._reuse.allocate(allocation_id, demand_id, batch_id, liters, batch.liters)

    @action
    def ship_water(self, shipment_id, allocation_id, liters, *, at, basis=None):
        allocation = self._reuse.allocations[allocation_id]
        demand = self._reuse.open_demand(allocation.demand_id)
        evidence, mode = self._release_evidence(allocation.batch_id, demand.purpose, at, basis)
        evidence_id = evidence.report_id if mode in CREDENTIAL_MODES else evidence.id
        return self._reuse.ship(shipment_id, allocation_id, liters, at, evidence_id, mode)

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
            view = {"batch": batch, "available_liters": self._reuse.available(batch_id, batch.liters),
                    "held": batch_id in self._quality.holds,
                    "latest_sample": self._quality.latest(batch_id, at)}
            if batch_id in self._blends.blends:
                view["blend"] = self._blends.blends[batch_id]
                view["latest_blend_report"] = self._blends.latest_open_report(batch_id, at)
            return view

    def blend(self, blend_id):
        with self._lock:
            return self._blends.blends[blend_id]

    def blend_report(self, report_id):
        with self._lock:
            return self._blends.reports[report_id]

    def blend_credential(self, blend_id, purpose, *, at, basis):
        moment(at)
        with self._lock:
            return self._blends.credential(blend_id, purpose, at, basis)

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
                "product_storage": sum(b.liters for b in self._treatment.batches.values())
                    - sum(self._reuse.diverted.values()) - shipped,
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
