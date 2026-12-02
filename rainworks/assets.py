"""Treatment-train service life and physical isolation, separate from water quality."""

from dataclasses import dataclass, replace
from .errors import OperationRejected, name, positive


@dataclass(frozen=True)
class Train:
    id: str
    batch_capacity: int
    filter_capacity: int
    used_liters: int = 0
    active_job: str | None = None
    isolation: str | None = None
    service_count: int = 0


class AssetBook:
    def __init__(self):
        self._trains = {}

    def register(self, train_id, batch_capacity, filter_capacity):
        name(train_id, "train_id")
        positive(batch_capacity, "batch_capacity")
        positive(filter_capacity, "filter_capacity")
        if train_id in self._trains:
            raise OperationRejected("train_exists")
        train = Train(train_id, batch_capacity, filter_capacity)
        self._trains[train_id] = train
        return train

    def get(self, train_id):
        return self._trains[train_id]

    def snapshot(self):
        return tuple(self._trains.values())

    def check_start(self, train_id, liters):
        train = self.get(train_id)
        reasons = []
        if train.active_job is not None:
            reasons.append("train_busy")
        if train.isolation is not None:
            reasons.append("train_isolated")
        if liters > train.batch_capacity:
            reasons.append("batch_capacity_exceeded")
        if train.used_liters + liters > train.filter_capacity:
            reasons.append("filter_service_required")
        if reasons:
            raise OperationRejected(*reasons)

    def start(self, train_id, job_id, liters):
        self.check_start(train_id, liters)
        train = self.get(train_id)
        self._trains[train_id] = replace(
            train, active_job=job_id, used_liters=train.used_liters + liters,
        )

    def complete(self, train_id, job_id, *, aborted=False):
        train = self.get(train_id)
        if train.active_job != job_id:
            raise OperationRejected("job_not_on_train")
        if train.isolation is not None and not aborted:
            raise OperationRejected("train_isolated")
        self._trains[train_id] = replace(train, active_job=None)

    def transferred_away(self, train_id, job_id):
        """Clear a fully emptied source order from its train.

        Only its custody ends here: the train stays isolated and keeps its consumed
        filter life until the service entry point physically repairs it.
        """
        train = self.get(train_id)
        if train.active_job != job_id:
            raise OperationRejected("job_not_on_train")
        self._trains[train_id] = replace(train, active_job=None)
        return self._trains[train_id]

    def isolate(self, train_id, reason):
        name(reason, "reason")
        train = replace(self.get(train_id), isolation=reason)
        self._trains[train_id] = train
        return train

    def service(self, train_id, reference):
        name(reference, "reference")
        train = self.get(train_id)
        if train.active_job is not None:
            raise OperationRejected("active_water_requires_disposition")
        train = replace(train, isolation=None, used_liters=0,
                        service_count=train.service_count + 1)
        self._trains[train_id] = train
        return train
