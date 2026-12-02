"""In-memory stormwater ledger for one facility.

In addition to the original volume/sample/quota bookkeeping, the ledger can
optionally track *source-limited* (restricted) water.  When the capability is
enabled a whole inflow batch may be flagged as restricted, and measured
restricted-liter readings may be attached to already-recorded transfers.

The source upper bound of a proposed discharge is the largest number of
restricted liters that batch could carry over *all* integer allocations that
are consistent with every recorded water event and every accepted reading.
The bound is computed exactly with a small time-expanded flow solver
(see :func:`source_restricted_upper_bound`).  Actual discharges never assign a
source composition: they are unlabeled removals, so all still-possible
compositions of the remaining stock are preserved.
"""

import sys
from collections import deque
from dataclasses import dataclass, replace
from functools import wraps
from threading import RLock
from typing import Mapping

sys.setrecursionlimit(100000)


class RequestRejected(ValueError):
    """A business rule blocked a validly formed request."""

    def __init__(self, *reasons: str):
        self.reasons = reasons
        super().__init__(", ".join(reasons))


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
    seq: int = 0
    ref: int | None = None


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


# ---------------------------------------------------------------------------
# Source-allocation engine
#
# Restricted liters are a single integer commodity moving through a
# time-expanded network:
#
#   * one node B(p, i) per pond p and water-event boundary i (after the
#     first i water events);
#   * a continuation arc B(p, i-1) -> B(p, i) for every pond at every event,
#     capped by the pond's known total volume after that event -- its flow is
#     the restricted stock left in the pond across the event;
#   * a transfer arc B(source, i-1) -> B(destination, i) capped by the
#     transferred liters, fixed to the measured value when a reading exists;
#   * a fixed injection arc S -> B(p, i) for the stored part of a
#     restricted-flagged inflow (the overflow part never enters a pond and is
#     therefore absent from the pond allocation);
#   * discharge arcs B(p, i-1) -> T capped by the discharged liters (the
#     composition is deliberately left free);
#   * terminal arcs B(p, M) -> T carrying the final stock, and a return arc
#     T -> S that closes the bookkeeping cycle.
#
# A proposed discharge is appended as one extra step; its arc carries a
# candidate lower bound `min_restricted` and the feasibility test asks whether
# an allocation with at least that many restricted liters in the batch exists.
# Binary search on that monotone predicate yields the exact maximum.
# ---------------------------------------------------------------------------

_WATER_KINDS = ("inflow", "transfer", "discharge")
_FLOW_INF = 10**18


class _Dinic:
    """Minimal integer-capacity max-flow implementation."""

    __slots__ = ("n", "graph")

    def __init__(self, n: int):
        self.n = n
        self.graph: list[list[list]] = [[] for _ in range(n)]

    def add_edge(self, u: int, v: int, capacity: int) -> None:
        graph = self.graph
        graph[u].append([v, len(graph[v]), capacity])
        graph[v].append([u, len(graph[u]) - 1, 0])

    def max_flow(self, source: int, sink: int) -> int:
        total = 0
        while True:
            level = [-1] * self.n
            level[source] = 0
            queue = deque([source])
            while queue:
                u = queue.popleft()
                for v, _rev, cap in self.graph[u]:
                    if cap > 0 and level[v] == -1:
                        level[v] = level[u] + 1
                        queue.append(v)
            if level[sink] == -1:
                return total

            next_edge = [0] * self.n

            def dfs(u: int, pushed: int) -> int:
                if u == sink:
                    return pushed
                while next_edge[u] < len(self.graph[u]):
                    edge = self.graph[u][next_edge[u]]
                    v, rev, cap = edge
                    if cap > 0 and level[v] == level[u] + 1:
                        sent = dfs(v, min(pushed, cap))
                        if sent:
                            edge[2] -= sent
                            self.graph[v][rev][2] += sent
                            return sent
                    next_edge[u] += 1
                return 0

            while True:
                sent = dfs(source, _FLOW_INF)
                if not sent:
                    break
                total += sent


def source_allocation_feasible(
    water_events: tuple[Event, ...] | list[Event],
    pond_names: tuple[str, ...] | list[str],
    restricted_seqs: frozenset[int] | set[int],
    readings: Mapping[int, int],
    query: tuple[str, int, int] | None = None,
) -> bool:
    """Return whether an integer restricted-water allocation exists.

    ``query`` is ``(pond, liters, min_restricted)`` and adds a hypothetical
    discharge of ``liters`` from ``pond`` whose restricted share is at least
    ``min_restricted``.  ``readings`` maps a transfer event ``seq`` to its
    accepted measured restricted liters.
    """
    ponds = tuple(pond_names)
    pond_count = len(ponds)
    pond_index = {name: i for i, name in enumerate(ponds)}

    # Replay the known total volumes at every water-event boundary.
    volumes = {pond: 0 for pond in ponds}
    volume_after = [dict(volumes)]
    for event in water_events:
        if event.kind == "inflow":
            volumes[event.pond] += event.stored
        elif event.kind == "transfer":
            volumes[event.pond] -= event.liters
            volumes[event.destination] += event.liters
        else:  # discharge
            volumes[event.pond] -= event.liters
        volume_after.append(dict(volumes))

    event_count = len(water_events)
    last_boundary = event_count + (1 if query is not None else 0)

    def node(pond: str, boundary: int) -> int:
        return boundary * pond_count + pond_index[pond]

    source_node = pond_count * (last_boundary + 1)
    sink_node = source_node + 1
    super_source = source_node + 2
    super_sink = source_node + 3
    node_count = source_node + 4

    arcs: list[tuple[int, int, int, int]] = []

    def add_arc(u: int, v: int, lower: int, upper: int) -> bool:
        if lower < 0 or upper < lower:
            return False
        arcs.append((u, v, lower, upper))
        return True

    for index, event in enumerate(water_events, start=1):
        post_volume = volume_after[index]
        # Stock continuation for every pond through this event.
        for pond in ponds:
            if not add_arc(node(pond, index - 1), node(pond, index), 0,
                           post_volume[pond]):
                return False

        if event.kind == "inflow":
            # Only the stored part enters the pond; a flagged batch is wholly
            # restricted, so its stored liters are a fixed restricted supply.
            if event.seq in restricted_seqs and event.stored > 0:
                if not add_arc(source_node, node(event.pond, index),
                               event.stored, event.stored):
                    return False
        elif event.kind == "transfer":
            # An accepted reading is an exact measurement of the restricted
            # liters carried by this transfer: fix the arc to [m, m].
            measured = readings.get(event.seq)
            if measured is None:
                lower, upper = 0, event.liters
            else:
                lower = upper = measured
            if not add_arc(node(event.pond, index - 1),
                           node(event.destination, index), lower, upper):
                return False
        else:  # discharge: composition is unobserved and stays free
            if not add_arc(node(event.pond, index - 1), sink_node,
                           0, event.liters):
                return False

    if query is None:
        for pond in ponds:
            if not add_arc(node(pond, event_count), sink_node, 0,
                           volume_after[event_count][pond]):
                return False
    else:
        query_pond, query_liters, query_min = query
        if (query_pond not in pond_index or query_liters <= 0
                or query_min < 0 or query_min > query_liters):
            return False
        volumes_after_query = dict(volume_after[event_count])
        volumes_after_query[query_pond] -= query_liters
        if volumes_after_query[query_pond] < 0:
            return False
        query_boundary = event_count + 1
        # The queried discharge is one more event step; its continuation arc
        # carries the leftover stock and is capped by the leftover volume.
        for pond in ponds:
            if not add_arc(node(pond, event_count), node(pond, query_boundary),
                           0, volumes_after_query[pond]):
                return False
        if not add_arc(node(query_pond, event_count), sink_node,
                       query_min, query_liters):
            return False
        for pond in ponds:
            if not add_arc(node(pond, query_boundary), sink_node, 0,
                           volumes_after_query[pond]):
                return False

    # Close the transshipment into a circulation so lower-bound feasibility
    # can be tested with the standard super-source/super-sink transform.
    if not add_arc(sink_node, source_node, 0, _FLOW_INF):
        return False

    dinic = _Dinic(node_count)
    balance = [0] * node_count
    required_from_super_source = 0
    for u, v, lower, upper in arcs:
        if upper - lower > 0:
            dinic.add_edge(u, v, upper - lower)
        balance[u] -= lower
        balance[v] += lower
    for current, net in enumerate(balance):
        if net > 0:
            dinic.add_edge(super_source, current, net)
            required_from_super_source += net
        elif net < 0:
            dinic.add_edge(current, super_sink, -net)

    if required_from_super_source == 0:
        return True
    return dinic.max_flow(super_source, super_sink) == required_from_super_source


def source_restricted_upper_bound(
    water_events: tuple[Event, ...] | list[Event],
    pond_names: tuple[str, ...] | list[str],
    restricted_seqs: frozenset[int] | set[int],
    readings: Mapping[int, int],
    pond: str,
    liters: int,
) -> int:
    """Maximum restricted liters a discharge of ``liters`` from ``pond`` can
    carry under every allocation consistent with the recorded evidence."""
    low, high, best = 0, liters, 0
    # Predicate P(mid): an allocation exists with the query arc carrying at
    # least `mid` restricted liters.  P is monotone, so binary search gives
    # the exact maximum.
    while low <= high:
        mid = (low + high) // 2
        if source_allocation_feasible(
            water_events, pond_names, restricted_seqs, readings,
            query=(pond, liters, mid),
        ):
            best = mid
            low = mid + 1
        else:
            high = mid - 1
    return best


class FacilityLedger:
    def __init__(
        self,
        capacities: Mapping[str, int],
        *,
        period_seconds: int,
        discharge_limit: int,
        sample_max_age_seconds: int,
        period_origin: int = 0,
        source_limits: bool = False,
        restricted_discharge_limit: int | None = None,
    ):
        self._period_seconds = _integer(period_seconds, "period_seconds", 1)
        self._limit = _integer(discharge_limit, "discharge_limit")
        self._sample_max_age = _integer(sample_max_age_seconds, "sample_max_age_seconds")
        self._origin = _integer(period_origin, "period_origin")
        if type(source_limits) is not bool:
            raise ValueError("source_limits must be a boolean")
        self._source_limits = source_limits
        if restricted_discharge_limit is not None:
            self._restricted_limit: int | None = _integer(
                restricted_discharge_limit, "restricted_discharge_limit"
            )
        else:
            self._restricted_limit = None
        if self._source_limits and self._restricted_limit is None:
            raise ValueError(
                "restricted_discharge_limit is required when source_limits is enabled"
            )
        self._last_at = self._origin
        self._ponds = {}
        for name, capacity in capacities.items():
            if not isinstance(name, str) or not name.strip():
                raise ValueError("pond names must be nonempty strings")
            self._ponds[name] = _Pond(_integer(capacity, "capacity"))
        self._history: list[Event] = []
        self._periods: dict[int, PeriodTotals] = {}
        self._lock = RLock()
        self._seq = 0
        # Source-limiting state (only consulted when _source_limits is True).
        self._restricted_inflows: set[int] = set()
        self._transfer_readings: dict[int, int] = {}

    def _check_time(self, at: int) -> None:
        _integer(at, "at", self._origin)
        if at < self._last_at:
            raise RequestRejected("out_of_order")

    def _append(self, event: Event) -> Event:
        self._seq += 1
        event = replace(event, seq=self._seq)
        self._history.append(event)
        self._last_at = event.at
        return event

    @property
    def source_limits_enabled(self) -> bool:
        return self._source_limits

    @_locked
    def enable_source_limits(self, restricted_discharge_limit: int) -> None:
        """Turn on source-limited discharge after construction."""
        self._restricted_limit = _integer(
            restricted_discharge_limit, "restricted_discharge_limit"
        )
        self._source_limits = True

    @_locked
    def history(self) -> tuple[Event, ...]:
        return tuple(self._history)

    @_locked
    def volume(self, pond: str) -> int:
        return self._ponds[pond].volume

    @_locked
    def period_totals(self, at: int) -> PeriodTotals:
        _integer(at, "at", self._origin)
        start = at - (at - self._origin) % self._period_seconds
        return self._periods.get(
            start, PeriodTotals(start, start + self._period_seconds, 0, 0, self._limit)
        )

    @_locked
    def inflow(
        self, pond: str, liters: int, *, at: int, restricted: bool = False
    ) -> Event:
        self._check_time(at)
        _integer(liters, "liters", 1)
        if type(restricted) is not bool:
            raise ValueError("restricted must be a boolean")
        if restricted and not self._source_limits:
            raise RequestRejected("source_limits_disabled")
        pool = self._ponds[pond]
        stored = min(liters, pool.capacity - pool.volume)
        overflow = liters - stored
        if overflow:
            totals = self.period_totals(at)
            self._periods[totals.start] = PeriodTotals(
                totals.start, totals.end, totals.controlled,
                totals.overflow + overflow, totals.remaining,
            )
        pool.volume += stored
        pool.sample = None
        event = self._append(Event("inflow", at, pond, liters, stored, overflow))
        if restricted:
            self._restricted_inflows.add(event.seq)
        return event

    @_locked
    def transfer(self, source: str, destination: str, liters: int, *, at: int) -> Event:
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
        self._check_time(at)
        if type(passed) is not bool:
            raise ValueError("passed must be a boolean")
        pool = self._ponds[pond]
        sample = Event("sample", at, pond, passed=passed)
        pool.sample = sample
        return self._append(sample)

    # -- Source-limited discharge -----------------------------------------

    def _transfer_event_by_ref(self, transfer: Event | int) -> Event:
        if isinstance(transfer, Event):
            if transfer.kind != "transfer":
                raise ValueError("transfer reference must be a transfer Event")
            for event in self._history:
                if event.seq == transfer.seq:
                    if event is transfer and event.kind == "transfer":
                        return event
                    break
            raise ValueError("transfer Event is not part of this ledger's history")
        if type(transfer) is int:
            for event in self._history:
                if event.seq == transfer:
                    if event.kind == "transfer":
                        return event
                    raise ValueError(f"sequence {transfer} does not identify a transfer")
            raise ValueError(f"unknown event sequence: {transfer}")
        raise ValueError("transfer must be a transfer Event or its sequence number")

    def _source_bound_locked(self, pond: str, liters: int) -> int:
        water_events = tuple(
            event for event in self._history if event.kind in _WATER_KINDS
        )
        return source_restricted_upper_bound(
            water_events,
            tuple(self._ponds),
            frozenset(self._restricted_inflows),
            dict(self._transfer_readings),
            pond,
            liters,
        )

    @_locked
    def source_upper_bound(self, pond: str, liters: int) -> int:
        """Read-only upper bound on restricted liters in a proposed discharge.

        Returns the maximum restricted-water amount that a whole-liter
        discharge of ``liters`` from ``pond`` could carry in any integer
        allocation consistent with the recorded water events and accepted
        transfer readings.  Does not check samples or the period quota; those
        remain separate discharge conditions, and ``discharge`` re-runs the
        source judgement against the state at submission time.
        """
        if not self._source_limits:
            raise RequestRejected("source_limits_disabled")
        self._ponds[pond]  # KeyError for an unknown pond, matching other APIs
        _integer(liters, "liters", 1)
        if liters > self._ponds[pond].volume:
            raise RequestRejected("insufficient_volume")
        return self._source_bound_locked(pond, liters)

    # A couple of descriptive aliases for the read-only query.
    restricted_upper_bound = source_upper_bound

    @_locked
    def record_transfer_reading(
        self,
        transfer: Event | int,
        restricted_liters: int,
        *,
        at: int | None = None,
    ) -> Event:
        """Record the measured restricted liters carried by one transfer.

        ``transfer`` is the ``Event`` returned by :meth:`transfer` (or its
        ``seq``), so two transfers with the same timestamp are still
        individually addressable.  The reading must be an integer within the
        transferred volume and must admit at least one allocation consistent
        with all recorded water events and earlier readings; otherwise
        :class:`RequestRejected` is raised and nothing changes.
        """
        if not self._source_limits:
            raise RequestRejected("source_limits_disabled")
        transfer_event = self._transfer_event_by_ref(transfer)
        measured = _integer(restricted_liters, "restricted_liters")
        if at is None:
            at = self._last_at
        self._check_time(at)
        if transfer_event.seq in self._transfer_readings:
            raise RequestRejected("reading_already_recorded")
        if measured > transfer_event.liters:
            raise RequestRejected("reading_incompatible")

        merged_readings = dict(self._transfer_readings)
        merged_readings[transfer_event.seq] = measured
        water_events = tuple(
            event for event in self._history if event.kind in _WATER_KINDS
        )
        feasible = source_allocation_feasible(
            water_events,
            tuple(self._ponds),
            frozenset(self._restricted_inflows),
            merged_readings,
            None,
        )
        if not feasible:
            raise RequestRejected("reading_incompatible")

        self._transfer_readings[transfer_event.seq] = measured
        reading_event = Event(
            "source_reading",
            at,
            transfer_event.pond,
            liters=measured,
            destination=transfer_event.destination,
            ref=transfer_event.seq,
        )
        return self._append(reading_event)

    record_source_reading = record_transfer_reading

    @_locked
    def discharge(self, pond: str, liters: int, *, at: int) -> Event:
        self._check_time(at)
        _integer(liters, "liters", 1)
        pool = self._ponds[pond]
        totals = self.period_totals(at)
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
        if (
            self._source_limits
            and self._restricted_limit is not None
            and liters <= pool.volume
        ):
            # Judge the request against the WORST case still compatible with
            # the evidence.  An actual discharge never fixes its own source
            # share, so future bounds keep every residual composition open.
            bound = self._source_bound_locked(pond, liters)
            if bound > self._restricted_limit:
                reasons.append("restricted_limit_exceeded")
        if reasons:
            raise RequestRejected(*reasons)
        pool.volume -= liters
        self._periods[totals.start] = PeriodTotals(
            totals.start, totals.end, totals.controlled + liters,
            totals.overflow, totals.remaining - liters,
        )
        return self._append(Event("discharge", at, pond, liters))
