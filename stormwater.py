"""In-memory stormwater ledger for one facility."""

from dataclasses import dataclass
from functools import wraps
from threading import Lock
from typing import Mapping


class RequestRejected(ValueError):
    """A business rule blocked a validly formed request."""

    def __init__(self, *reasons: str):
        self.reasons = reasons
        super().__init__(", ".join(reasons))


@dataclass
class CommitOrder:
    """Exclusive commit lock shared with the connected treatment works.

    A plain (non-reentrant) lock models the single commit position: only the
    holder may append an event, and a second writer blocks until it is
    released. ``watermark`` is the timestamp of the last successful event.
    Every mutation on the ledger or on the works acquires ``lock`` and may only
    commit at ``at >= watermark``, so successful writes across both ledgers form
    one time-non-decreasing sequence.
    """

    lock: Lock
    watermark: int


@dataclass(frozen=True)
class Event:
    kind: str
    at: int
    pond: str
    liters: int = 0
    stored: int = 0
    overflow: int = 0
    destination: str | None = None
    passed: bool | None = None


@dataclass(frozen=True)
class PeriodTotals:
    start: int
    end: int
    controlled: int
    overflow: int
    remaining: int


@dataclass
class _Pond:
    capacity: int
    volume: int = 0
    sample: Event | None = None


def _integer(value: int, name: str, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return value


def _locked(method):
    @wraps(method)
    def call(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)

    return call


class FacilityLedger:
    def __init__(
        self,
        capacities: Mapping[str, int],
        *,
        period_seconds: int,
        discharge_limit: int,
        sample_max_age_seconds: int,
        period_origin: int = 0,
    ):
        self._period_seconds = _integer(period_seconds, "period_seconds", 1)
        self._limit = _integer(discharge_limit, "discharge_limit")
        self._sample_max_age = _integer(sample_max_age_seconds, "sample_max_age_seconds")
        self._origin = _integer(period_origin, "period_origin")
        # -1 marks "no committed event yet"; the period_origin floor is still
        # enforced separately inside _check_time.
        self._order = CommitOrder(Lock(), -1)
        self._ponds = {}
        for name, capacity in capacities.items():
            if not isinstance(name, str) or not name.strip():
                raise ValueError("pond names must be nonempty strings")
            self._ponds[name] = _Pond(_integer(capacity, "capacity"))
        self._history: list[Event] = []
        self._periods: dict[int, PeriodTotals] = {}

    @property
    def _lock(self) -> Lock:
        return self._order.lock

    @property
    def commit_order(self) -> CommitOrder:
        """The shared lock and watermark; the works join this same order."""
        return self._order

    @property
    def last_event_at(self) -> int:
        """Timestamp of the last successful event, without scanning the history."""
        return self._order.watermark

    def _check_time(self, at: int) -> None:
        _integer(at, "at", self._origin)
        if at < self._order.watermark:
            raise RequestRejected("out_of_order")

    def _append(self, event: Event) -> Event:
        self._history.append(event)
        self._order.watermark = event.at
        return event

    @_locked
    def history(self) -> tuple[Event, ...]:
        return tuple(self._history)

    @_locked
    def volume(self, pond: str) -> int:
        return self._ponds[pond].volume

    @_locked
    def period_totals(self, at: int) -> PeriodTotals:
        return self._period_totals(at)

    def _period_totals(self, at: int) -> PeriodTotals:
        _integer(at, "at", self._origin)
        start = at - (at - self._origin) % self._period_seconds
        return self._periods.get(
            start, PeriodTotals(start, start + self._period_seconds, 0, 0, self._limit)
        )

    @_locked
    def inflow(self, pond: str, liters: int, *, at: int) -> Event:
        return self._inflow(pond, liters, at=at)

    def _inflow(self, pond: str, liters: int, *, at: int) -> Event:
        self._check_time(at)
        _integer(liters, "liters", 1)
        pool = self._ponds[pond]
        stored = min(liters, pool.capacity - pool.volume)
        overflow = liters - stored
        if overflow:
            totals = self._period_totals(at)
            self._periods[totals.start] = PeriodTotals(
                totals.start, totals.end, totals.controlled,
                totals.overflow + overflow, totals.remaining,
            )
        pool.volume += stored
        pool.sample = None
        return self._append(Event("inflow", at, pond, liters, stored, overflow))

    @_locked
    def transfer(self, source: str, destination: str, liters: int, *, at: int) -> Event:
        return self._transfer(source, destination, liters, at=at)

    def _transfer(self, source: str, destination: str, liters: int, *, at: int) -> Event:
        self._check_time(at)
        _integer(liters, "liters", 1)
        if source == destination:
            raise ValueError("source and destination must differ")
        sender = self._ponds[source]
        receiver = self._ponds[destination]
        reasons = []
        if liters > sender.volume:
            reasons.append("insufficient_volume")
        if liters > receiver.capacity - receiver.volume:
            reasons.append("insufficient_capacity")
        if reasons:
            raise RequestRejected(*reasons)
        sender.volume -= liters
        receiver.volume += liters
        receiver.sample = None
        return self._append(Event("transfer", at, source, liters, liters, destination=destination))

    @_locked
    def record_sample(self, pond: str, *, passed: bool, at: int) -> Event:
        return self._record_sample(pond, passed=passed, at=at)

    def _record_sample(self, pond: str, *, passed: bool, at: int) -> Event:
        self._check_time(at)
        if type(passed) is not bool:
            raise ValueError("passed must be a boolean")
        pool = self._ponds[pond]
        sample = Event("sample", at, pond, passed=passed)
        pool.sample = sample
        return self._append(sample)

    @_locked
    def discharge(self, pond: str, liters: int, *, at: int) -> Event:
        return self._discharge(pond, liters, at=at)

    def _discharge(self, pond: str, liters: int, *, at: int) -> Event:
        self._check_time(at)
        _integer(liters, "liters", 1)
        pool = self._ponds[pond]
        totals = self._period_totals(at)
        reasons = []
        if pool.sample is None:
            reasons.append("sample_required")
        else:
            if at - pool.sample.at > self._sample_max_age:
                reasons.append("sample_expired")
            if not pool.sample.passed:
                reasons.append("sample_failed")
        if liters > pool.volume:
            reasons.append("insufficient_volume")
        if liters > totals.remaining:
            reasons.append("discharge_limit_exceeded")
        if reasons:
            raise RequestRejected(*reasons)
        pool.volume -= liters
        self._periods[totals.start] = PeriodTotals(
            totals.start, totals.end, totals.controlled + liters,
            totals.overflow, totals.remaining - liters,
        )
        return self._append(Event("discharge", at, pond, liters))

    @_locked
    def withdraw_for_treatment(self, pond: str, liters: int, *, at: int) -> Event:
        return self._withdraw_for_treatment(pond, liters, at=at)

    def _withdraw_for_treatment(self, pond: str, liters: int, *, at: int) -> Event:
        """Move raw water into a treatment work order, without an outfall release."""
        self._check_time(at)
        _integer(liters, "liters", 1)
        pool = self._ponds[pond]
        if liters > pool.volume:
            raise RequestRejected("insufficient_volume")
        pool.volume -= liters
        return self._append(Event("treatment_withdrawal", at, pond, liters))

    @_locked
    def water_totals(self) -> dict[str, int]:
        """A coherent raw-water accounting snapshot, including outfalls and overflow."""
        return self._water_totals()

    def _water_totals(self) -> dict[str, int]:
        """Lock-free variant for callers (the works) already holding commit_order."""
        return {
            "inflow": sum(e.liters for e in self._history if e.kind == "inflow"),
            "raw_storage": sum(p.volume for p in self._ponds.values()),
            "controlled_outfall": sum(e.liters for e in self._history if e.kind == "discharge"),
            "overflow": sum(e.overflow for e in self._history),
            "treatment_withdrawal": sum(e.liters for e in self._history
                                        if e.kind == "treatment_withdrawal"),
        }
