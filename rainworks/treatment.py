"""Physical work-in-process, finished batches, and process loss."""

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


@dataclass(frozen=True)
class ProductBatch:
    id: str
    work_order: str | None
    liters: int
    produced_at: int
    kind: str = "treatment"


class TreatmentBook:
    def __init__(self):
        self.orders = {}
        self.batches = {}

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
        if output_liters > order.raw_liters:
            raise OperationRejected("output_exceeds_input")
        if at < order.started_at:
            raise OperationRejected("completion_before_start")
        return order

    def finish(self, job_id, batch_id, output_liters, at):
        order = self.check_finish(job_id, batch_id, output_liters, at)
        batch = ProductBatch(batch_id, job_id, output_liters, at)
        self.batches[batch_id] = batch
        self.orders[job_id] = replace(order, status="completed", completed_at=at,
            output_batch=batch_id, waste_liters=order.raw_liters-output_liters)
        return batch

    def abort(self, job_id, at):
        order = self.running(job_id)
        if at < order.started_at:
            raise OperationRejected("completion_before_start")
        order = replace(order, status="aborted", completed_at=at,
                        waste_liters=order.raw_liters)
        self.orders[job_id] = order
        return order

    def register_blend(self, batch_id, liters, at):
        """Register a blended product batch created without a treatment work order."""
        name(batch_id, "batch_id")
        positive(liters, "liters")
        if batch_id in self.batches:
            raise OperationRejected("batch_exists")
        batch = ProductBatch(batch_id, None, liters, at, kind="blend")
        self.batches[batch_id] = batch
        return batch

    def totals(self):
        return {
            "work_in_process": sum(x.raw_liters for x in self.orders.values()
                                   if x.status == "running"),
            "process_waste": sum(x.waste_liters for x in self.orders.values()),
        }
