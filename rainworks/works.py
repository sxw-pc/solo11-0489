"""Public facility operations joining raw water, process equipment and customer custody."""

from dataclasses import dataclass
from functools import wraps
from inspect import signature
from threading import RLock

from stormwater import RequestRejected
from .assets import AssetBook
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
    def transfer_isolated_water(self, transfer_id, job_id, liters, *, destination_train=None,
                                destination_job=None, destination_pond=None, at):
        """Confirm one whole-litre handover of isolated work-in-process water.

        Every check is taken against the two field states at submission time: the
        source order's untouched remainder, the receiving train's readiness and
        spare filter life, or the receiving pond's free capacity. Only once all of
        them pass is the ledger, equipment book and work-order history changed,
        together.
        """
        if (destination_train is None) == (destination_pond is None):
            raise OperationRejected("exactly_one_destination_required")
        if destination_train is not None and destination_job is None:
            raise OperationRejected("destination_job_required")
        if destination_train is None and destination_job is not None:
            raise OperationRejected("destination_job_without_train")
        if transfer_id in self._treatment.transfers:
            raise OperationRejected("transfer_exists")
        source = self._treatment.check_transfer(transfer_id, job_id, liters)
        if source.source_kind != "pond":
            raise OperationRejected("transfer_source_not_pond")
        if self._assets.get(source.train_id).isolation is None:
            raise OperationRejected("source_train_not_isolated")

        if destination_train is not None:
            if destination_train == source.train_id:
                raise OperationRejected("destination_train_is_source")
            self._treatment.check_new(destination_job)
            self._assets.check_start(destination_train, liters)
            # Validate everything else, then sign the new job onto the spare train.
            self._assets.start(destination_train, destination_job, liters)
            self._treatment.begin(destination_job, destination_train, "transfer",
                                  job_id, liters, at)
            transfer = self._treatment.apply_transfer(
                transfer_id, source, liters, at, destination_job=destination_job)
        else:
            # The ledger performs its own capacity check and write under one lock,
            # so a direct inflow cannot slip between them and overfill the pond.
            try:
                self._ledger.receive_from_isolation(destination_pond, liters, at=at)
            except RequestRejected as rejection:
                raise OperationRejected(*rejection.reasons) from None
            transfer = self._treatment.apply_transfer(
                transfer_id, source, liters, at, destination_pond=destination_pond)
        if self._treatment.orders[job_id].status == "transferred":
            self._assets.transferred_away(source.train_id, job_id)
        return transfer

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

    def train(self, train_id):
        with self._lock:
            return self._assets.get(train_id)

    def work_order(self, job_id):
        with self._lock:
            return self._treatment.orders[job_id]

    def transfers_for(self, job_id):
        """The confirmed handovers recorded against one source work order."""
        with self._lock:
            return self._treatment.transfers_for(job_id)

    def transfer(self, transfer_id):
        with self._lock:
            return self._treatment.transfers[transfer_id]

    def disposal_advice(self, *, at):
        """Rank the permitted ways to clear currently isolated trains for service.

        This is a recommendation only. It reads the live ledger and equipment book,
        never moves water, and the operator still chooses and confirms each handover.

        The default preference is to keep the water in processing: a ready spare
        train is offered first, and any litres beyond its current batch are held for
        that train's next batch after completion. Returning water to a pond comes
        after that because it invalidates the pond's sample; a pond option that
        would block a pending discharge is ranked last and flagged. The plan states
        the tradeoff, not a second policy: both routes stay executable.
        """
        moment(at)
        with self._lock:
            ponds = self._ledger.pond_levels()
            advice = []
            for order in self._treatment.orders.values():
                if order.status != "running" or order.source_kind != "pond":
                    continue
                train = self._assets.get(order.train_id)
                if train.isolation is None:
                    continue
                options = []
                for spare in self._assets.snapshot():
                    if spare.id == train.id or spare.active_job is not None \
                            or spare.isolation is not None:
                        continue
                    liters = min(order.remaining_liters, spare.batch_capacity,
                                 spare.filter_capacity - spare.used_liters)
                    if liters <= 0:
                        continue
                    options.append({
                        "kind": "train", "train_id": spare.id, "liters": liters,
                        "blocks_pending_discharge": False,
                        "effect": "new work order continues processing; filter life "
                                  "is charged by the litres actually received",
                    })
                for pond_id, pond in ponds.items():
                    liters = min(order.remaining_liters, pond["capacity"] - pond["volume"])
                    if liters <= 0:
                        continue
                    risk = bool(self._ledger.dispatch_at_risk(pond_id, liters, at=at))
                    options.append({
                        "kind": "pond", "pond_id": pond_id, "liters": liters,
                        "blocks_pending_discharge": risk,
                        "effect": "pond storage rises and its valid sample is invalidated",
                    })
                options.sort(key=lambda d: (
                    d["kind"] != "train", d["blocks_pending_discharge"],
                    -d["liters"], d.get("train_id") or d.get("pond_id")))

                recommended = options[0] if options else None
                deferred = None
                if recommended and recommended["kind"] == "train":
                    remainder = order.remaining_liters - recommended["liters"]
                    spare = self._assets.get(recommended["train_id"])
                    residual_filter = (spare.filter_capacity - spare.used_liters
                                       - recommended["liters"])
                    if remainder > 0 and residual_filter >= remainder:
                        deferred = {
                            "kind": "train", "train_id": spare.id, "liters": remainder,
                            "when": "after the current batch completes",
                            "effect": "same train continues with its remaining filter life",
                        }
                advice.append({
                    "job_id": order.id, "train_id": train.id,
                    "remaining_liters": order.remaining_liters,
                    "destinations": tuple(options),
                    "recommended": recommended,
                    "deferred": deferred,
                    "tradeoff": ("default keeps the water in processing and preserves the "
                                 "receiving pond's sample for any pending discharge; the "
                                 "source train stays unavailable for service until the "
                                 "deferred handover clears it"),
                })
            return tuple(advice)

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
                "external_inflow": raw["inflow"],
                # Informational only: these litres are already inside the facility.
                "isolation_return": raw["isolation_return"],
                "raw_storage": raw["raw_storage"],
                "product_storage": sum(b.liters for b in self._treatment.batches.values()) - shipped,
                "customer_custody": sum(s.custody for s in self._reuse.shipments.values()),
                "consumed": sum(s.consumed for s in self._reuse.shipments.values()),
                "return_storage": sum(r.liters-r.processed for r in self._reuse.returns.values()),
                "controlled_outfall": raw["controlled_outfall"],
                "overflow": raw["overflow"],
                **self._treatment.totals(),
            }
            totals["accounted"] = sum(value for key, value in totals.items()
                                      if key not in {"inflow", "external_inflow",
                                                     "isolation_return"})
            totals["difference"] = total_inflow - totals["accounted"]
            return totals
