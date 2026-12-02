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
        if not sample.permits("irrigation"):
            self.hold(batch_id, at, "analytical_failure")
        return sample

    def latest(self, batch_id, at):
        candidates = [x for x in self.analyses.values() if x.batch_id == batch_id and x.at <= at]
        return max(candidates, key=lambda sample: (sample.at, sample.sequence)) if candidates else None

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

    def latest_recorded(self, batch_id, accepted_at):
        """The newest result already on file when a future commitment is accepted."""
        candidates = [x for x in self.analyses.values()
                      if x.batch_id == batch_id and x.at <= accepted_at]
        return max(candidates, key=lambda sample: (sample.at, sample.sequence)) if candidates else None

    def check_recorded(self, batch_id, purpose, accepted_at, valid_at):
        """Check a future pickup using only results registered at acceptance.

        A sample recorded after acceptance cannot be assumed, so a planned delivery
        is only accepted when the evidence already on file will still be valid and
        suitable at the expected pickup moment.
        """
        if purpose not in LIMITS:
            raise ValueError("unknown reuse purpose")
        if valid_at < accepted_at:
            raise ValueError("valid_at cannot precede acceptance")
        if batch_id in self.holds:
            raise OperationRejected("product_held")
        sample = self.latest_recorded(batch_id, accepted_at)
        if sample is None:
            raise OperationRejected("product_sample_required")
        if valid_at - sample.at > self.max_age:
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
