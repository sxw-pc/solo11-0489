"""Customer commitments, physical custody, returned water and product recall."""

from dataclasses import dataclass, replace
from .errors import OperationRejected, name, positive
from .quality import LIMITS


@dataclass(frozen=True)
class Demand:
    id: str
    customer: str
    purpose: str
    liters: int
    due_at: int
    cancelled: bool = False


@dataclass(frozen=True)
class Allocation:
    id: str
    demand_id: str
    batch_id: str
    liters: int
    shipped: int = 0
    released: int = 0

    @property
    def reserved(self):
        return self.liters - self.shipped - self.released


@dataclass(frozen=True)
class Shipment:
    id: str
    allocation_id: str
    demand_id: str
    batch_id: str
    customer: str
    liters: int
    at: int
    sample_id: str
    basis: str = "direct"
    returned: int = 0
    consumed: int = 0

    @property
    def custody(self):
        return self.liters - self.returned - self.consumed


@dataclass(frozen=True)
class ReturnLot:
    id: str
    shipment_id: str
    liters: int
    received_at: int
    processed: int = 0


@dataclass(frozen=True)
class Recall:
    shipment_id: str
    reason: str
    opened_at: int
    acknowledged_at: int | None = None
    closed_at: int | None = None
    exposure_reference: str | None = None


class ReuseBook:
    def __init__(self):
        self.demands = {}
        self.allocations = {}
        self.shipments = {}
        self.returns = {}
        self.recalls = {}
        self.diverted = {}

    def request(self, demand_id, customer, purpose, liters, due_at):
        name(demand_id, "demand_id")
        name(customer, "customer")
        positive(liters, "liters")
        if purpose not in LIMITS:
            raise ValueError("unknown reuse purpose")
        if demand_id in self.demands:
            raise OperationRejected("demand_exists")
        demand = Demand(demand_id, customer, purpose, liters, due_at)
        self.demands[demand_id] = demand
        return demand

    def open_demand(self, demand_id):
        demand = self.demands[demand_id]
        if demand.cancelled:
            raise OperationRejected("demand_cancelled")
        return demand

    def available(self, batch_id, product_liters):
        return product_liters - self.diverted.get(batch_id, 0) - \
            sum(a.reserved + a.shipped for a in self.allocations.values()
                if a.batch_id == batch_id)

    def divert(self, batch_id, liters, product_liters):
        """Reserve uncommitted product liters for a blend, inside an atomic action."""
        positive(liters, "liters")
        if liters > self.available(batch_id, product_liters):
            raise OperationRejected("uncommitted_volume_exceeded")
        self.diverted[batch_id] = self.diverted.get(batch_id, 0) + liters
        return self.diverted[batch_id]

    def allocate(self, allocation_id, demand_id, batch_id, liters, product_liters):
        name(allocation_id, "allocation_id")
        positive(liters, "liters")
        demand = self.open_demand(demand_id)
        if allocation_id in self.allocations:
            raise OperationRejected("allocation_exists")
        committed = sum(a.reserved+a.shipped for a in self.allocations.values()
                        if a.demand_id == demand_id)
        if committed + liters > demand.liters:
            raise OperationRejected("demand_overcommitted")
        if liters > self.available(batch_id, product_liters):
            raise OperationRejected("product_already_committed")
        allocation = Allocation(allocation_id, demand_id, batch_id, liters)
        self.allocations[allocation_id] = allocation
        return allocation

    def ship(self, shipment_id, allocation_id, liters, at, sample_id, basis="direct"):
        name(shipment_id, "shipment_id")
        positive(liters, "liters")
        if shipment_id in self.shipments:
            raise OperationRejected("shipment_exists")
        allocation = self.allocations[allocation_id]
        demand = self.open_demand(allocation.demand_id)
        if liters > allocation.reserved:
            raise OperationRejected("unreserved_delivery")
        shipment = Shipment(shipment_id, allocation_id, demand.id, allocation.batch_id,
                            demand.customer, liters, at, sample_id, basis)
        self.allocations[allocation_id] = replace(allocation, shipped=allocation.shipped+liters)
        self.shipments[shipment_id] = shipment
        return shipment

    def release(self, allocation_id):
        allocation = self.allocations[allocation_id]
        allocation = replace(allocation, released=allocation.released+allocation.reserved)
        self.allocations[allocation_id] = allocation
        return allocation

    def cancel(self, demand_id):
        demand = self.open_demand(demand_id)
        self.demands[demand_id] = replace(demand, cancelled=True)
        for allocation in tuple(self.allocations.values()):
            if allocation.demand_id == demand_id:
                self.release(allocation.id)
        return self.demands[demand_id]

    def consume(self, shipment_id, liters):
        positive(liters, "liters")
        shipment = self.shipments[shipment_id]
        if shipment_id in self.recalls and self.recalls[shipment_id].closed_at is None:
            raise OperationRejected("recall_blocks_use")
        if liters > shipment.custody:
            raise OperationRejected("consumption_exceeds_custody")
        shipment = replace(shipment, consumed=shipment.consumed+liters)
        self.shipments[shipment_id] = shipment
        return shipment

    def receive(self, return_id, shipment_id, liters, at):
        name(return_id, "return_id")
        positive(liters, "liters")
        if return_id in self.returns:
            raise OperationRejected("return_exists")
        shipment = self.shipments[shipment_id]
        if liters > shipment.custody:
            raise OperationRejected("return_exceeds_custody")
        lot = ReturnLot(return_id, shipment_id, liters, at)
        self.returns[return_id] = lot
        self.shipments[shipment_id] = replace(shipment, returned=shipment.returned+liters)
        return lot

    def check_reprocess(self, return_id, liters):
        lot = self.returns[return_id]
        if liters > lot.liters - lot.processed:
            raise OperationRejected("return_already_processed")

    def reprocess(self, return_id, liters):
        self.check_reprocess(return_id, liters)
        lot = self.returns[return_id]
        self.returns[return_id] = replace(lot, processed=lot.processed+liters)

    def recall(self, batch_id, reason, at):
        affected = []
        for shipment in self.shipments.values():
            if shipment.batch_id != batch_id:
                continue
            old = self.recalls.get(shipment.id)
            if old is None or old.closed_at is not None:
                self.recalls[shipment.id] = Recall(shipment.id, reason, at)
            affected.append(self.recalls[shipment.id])
        return tuple(affected)

    def acknowledge(self, shipment_id, customer, at):
        shipment = self.shipments[shipment_id]
        if customer != shipment.customer:
            raise OperationRejected("wrong_custodian")
        recall = self.recalls[shipment_id]
        if recall.closed_at is not None:
            raise OperationRejected("recall_closed")
        recall = replace(recall, acknowledged_at=at)
        self.recalls[shipment_id] = recall
        return recall

    def close_recall(self, shipment_id, at, exposure_reference=None):
        recall = self.recalls[shipment_id]
        shipment = self.shipments[shipment_id]
        if recall.closed_at is not None:
            return recall
        if recall.acknowledged_at is None:
            raise OperationRejected("custodian_acknowledgement_required")
        if shipment.custody:
            raise OperationRejected("water_still_in_custody")
        if shipment.consumed and not exposure_reference:
            raise OperationRejected("consumed_water_requires_investigation")
        if exposure_reference is not None:
            name(exposure_reference, "exposure_reference")
        recall = replace(recall, closed_at=at, exposure_reference=exposure_reference)
        self.recalls[shipment_id] = recall
        return recall

    def demand_status(self, demand_id, at):
        demand = self.demands[demand_id]
        allocated = [a for a in self.allocations.values() if a.demand_id == demand_id]
        delivered = sum(a.shipped for a in allocated)
        reserved = sum(a.reserved for a in allocated)
        return {"id": demand_id, "requested": demand.liters, "delivered": delivered,
                "reserved": reserved, "uncovered": demand.liters-delivered-reserved,
                "cancelled": demand.cancelled,
                "overdue_liters": max(0, demand.liters-delivered) if at > demand.due_at and not demand.cancelled else 0}

    def custody_report(self):
        return tuple({"shipment_id": shipment.id, "customer": shipment.customer,
                      "batch_id": shipment.batch_id, "custody_liters": shipment.custody,
                      "consumed_liters": shipment.consumed,
                      "recall_open": shipment.id in self.recalls and self.recalls[shipment.id].closed_at is None}
                     for shipment in self.shipments.values()
                     if shipment.custody or shipment.id in self.recalls and self.recalls[shipment.id].closed_at is None)
