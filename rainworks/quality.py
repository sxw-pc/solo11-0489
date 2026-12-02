"""Batch-specific analytical evidence and explicit product holds."""

from dataclasses import dataclass
from .errors import OperationRejected, name, positive


LIMITS = {"process": (5, 10), "irrigation": (20, 100)}


@dataclass(frozen=True)
class Analysis:
    id: str
    batch_id: str
    at: int
    turbidity: int
    bacteria: int
    sequence: int

    def permits(self, purpose):
        turbidity, bacteria = LIMITS[purpose]
        return self.turbidity <= turbidity and self.bacteria <= bacteria


@dataclass(frozen=True)
class Hold:
    batch_id: str
    at: int
    reason: str
    sequence: int


class QualityBook:
    def __init__(self, max_age):
        self.max_age = positive(max_age, "quality_max_age")
        self.analyses = {}
        self.holds = {}
        # Per-batch index in registration order. Lookups for one batch only
        # touch that batch's list, so evidence accumulated for other batches
        # never enters the dispatch path.
        self._by_batch = {}
        self._sequence = 0

    def record(self, sample_id, batch_id, at, turbidity, bacteria):
        name(sample_id, "sample_id")
        if sample_id in self.analyses:
            raise OperationRejected("sample_exists")
        if any(type(x) is not int or x < 0 for x in (turbidity, bacteria)):
            raise ValueError("analytical quantities must be nonnegative integers")
        self._sequence += 1
        sample = Analysis(sample_id, batch_id, at, turbidity, bacteria, self._sequence)
        self.analyses[sample_id] = sample
        self._by_batch.setdefault(batch_id, []).append(sample)
        if not sample.permits("irrigation"):
            self.hold(batch_id, at, "analytical_failure")
        return sample

    def latest(self, batch_id, at):
        # Only the target batch's index is read; other batches are never scanned.
        candidate = None
        for sample in self._by_batch.get(batch_id, ()):
            if sample.at <= at and (
                candidate is None
                or (sample.at, sample.sequence) > (candidate.at, candidate.sequence)
            ):
                candidate = sample
        return candidate

    def check(self, batch_id, purpose, at):
        if purpose not in LIMITS:
            raise ValueError("unknown reuse purpose")
        if batch_id in self.holds:
            raise OperationRejected("product_held")
        sample = self.latest(batch_id, at)
        if sample is None:
            raise OperationRejected("product_sample_required")
        if at - sample.at > self.max_age:
            raise OperationRejected("product_sample_expired")
        if not sample.permits(purpose):
            raise OperationRejected("quality_not_suitable")
        return sample

    def hold(self, batch_id, at, reason):
        name(reason, "reason")
        self._sequence += 1
        hold = Hold(batch_id, at, reason, self._sequence)
        self.holds[batch_id] = hold
        return hold

    def clear(self, batch_id, at):
        hold = self.holds[batch_id]
        sample = self.latest(batch_id, at)
        if sample is None or sample.sequence <= hold.sequence or not sample.permits("irrigation"):
            raise OperationRejected("fresh_passing_sample_required")
        if at - sample.at > self.max_age:
            raise OperationRejected("product_sample_expired")
        del self.holds[batch_id]
        return sample
