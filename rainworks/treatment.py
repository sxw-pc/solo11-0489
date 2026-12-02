"""Physical work-in-process, finished batches, process loss and water handover."""

from dataclasses import dataclass, replace
from .errors import OperationRejected, name, positive


@dataclass(frozen=True)
class WorkOrder:
    id: str
    train_id: str
    source_kind: str
    source_id: str
    raw_liters: int
    started_at: int
    status: str = "running"
    completed_at: int | None = None
    output_batch: str | None = None
    waste_liters: int = 0
    moved_liters: int = 0

    @property
    def remaining_liters(self):
        """Water still physically held by the source work order."""
        return self.raw_liters - self.moved_liters


@dataclass(frozen=True)
class ProductBatch:
    id: str
    work_order: str
    liters: int
    produced_at: int


@dataclass(frozen=True)
class Transfer:
    """One confirmed handover out of an isolated work order."""

    id: str
    source_job: str
    source_train: str
    liters: int
    at: int
    destination_job: str | None = None
    destination_pond: str | None = None


class TreatmentBook:
    def __init__(self):
        self.orders = {}
        self.batches = {}
        self.transfers = {}

    def check_new(self, job_id):
        name(job_id, "job_id")
        if job_id in self.orders:
            raise OperationRejected("work_order_exists")

    def begin(self, job_id, train_id, source_kind, source_id, liters, at):
        self.check_new(job_id)
        positive(liters, "liters")
        order = WorkOrder(job_id, train_id, source_kind, source_id, liters, at)
        self.orders[job_id] = order
        return order

    def running(self, job_id):
        order = self.orders[job_id]
        if order.status != "running":
            raise OperationRejected("work_order_not_running")
        return order

    def check_finish(self, job_id, batch_id, output_liters, at):
        order = self.running(job_id)
        name(batch_id, "batch_id")
        positive(output_liters, "output_liters")
        if batch_id in self.batches:
            raise OperationRejected("batch_exists")
        if output_liters > order.remaining_liters:
            raise OperationRejected("output_exceeds_input")
        if at < order.started_at:
            raise OperationRejected("completion_before_start")
        return order

    def finish(self, job_id, batch_id, output_liters, at):
        order = self.check_finish(job_id, batch_id, output_liters, at)
        batch = ProductBatch(batch_id, job_id, output_liters, at)
        self.batches[batch_id] = batch
        self.orders[job_id] = replace(order, status="completed", completed_at=at,
            output_batch=batch_id, waste_liters=order.remaining_liters-output_liters)
        return batch

    def abort(self, job_id, at):
        order = self.running(job_id)
        if at < order.started_at:
            raise OperationRejected("completion_before_start")
        order = replace(order, status="aborted", completed_at=at,
                        waste_liters=order.remaining_liters)
        self.orders[job_id] = order
        return order

    def check_transfer(self, transfer_id, job_id, liters):
        name(transfer_id, "transfer_id")
        positive(liters, "liters")
        order = self.orders[job_id]
        reasons = []
        if order.status != "running":
            reasons.append("work_order_not_running")
        if order.source_kind != "pond":
            reasons.append("transfer_source_not_pond")
        if liters > order.remaining_liters:
            reasons.append("transfer_exceeds_remaining")
        if transfer_id in self.transfers:
            reasons.append("transfer_exists")
        if reasons:
            raise OperationRejected(*reasons)
        return order

    def apply_transfer(self, transfer_id, order, liters, at, *,
                       destination_job=None, destination_pond=None):
        """Record the handover and update the source order's custody.

        Callers validate all ends first; this method is the single write step.
        """
        self.check_transfer(transfer_id, order.id, liters)
        transfer = Transfer(transfer_id, order.id, order.train_id, liters, at,
                            destination_job, destination_pond)
        self.transfers[transfer_id] = transfer
        moved = order.moved_liters + liters
        changes = {"moved_liters": moved}
        if order.raw_liters == moved:
            changes.update(status="transferred", completed_at=at)
        self.orders[order.id] = replace(order, **changes)
        return transfer

    def transfers_for(self, job_id):
        return tuple(t for t in self.transfers.values() if t.source_job == job_id)

    def totals(self):
        """Water and loss across orders.

        Handed-over litres belong to their new work order or receiving pond; they
        are no longer counted as work-in-process of the originating order.
        """
        return {
            "work_in_process": sum(x.remaining_liters for x in self.orders.values()
                                   if x.status == "running"),
            "process_waste": sum(x.waste_liters for x in self.orders.values()),
        }
