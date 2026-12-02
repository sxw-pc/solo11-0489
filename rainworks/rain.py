"""Rain-zone forecast commitments and the anti-overflow scheduling proof.

A ``RainCommitment`` joins the two existing ledgers:

* ``stormwater.FacilityLedger`` keeps pond volumes and records inflow /
  overflow at the moment water arrives.
* ``rainworks.assets.AssetBook`` occupies a filter train and deducts filter
  life from every real start.

The commitment never moves water itself.  Confirmation runs an exhaustive
feasibility proof over every mutually exclusive forecast branch and every
allowed shift.  Real extraction still happens through
``StormwaterWorks.begin_treatment``; the commitment guard only decides whether
an ordinary start would consume resources already promised to a confirmed
shift.  Finally the inflow events themselves prove whether the promise held.

Timing convention: when a planned withdrawal and a forecast inflow share a
second, acceptance books the inflow first (it is the stricter capacity test).
"""

from dataclasses import dataclass, field
from itertools import product
from typing import Any, Mapping, Sequence

from .errors import OperationRejected, name

# ---------------------------------------------------------------------------
# Input value objects
# ---------------------------------------------------------------------------


def _int(value: Any, field_name: str, *, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError(f"{field_name} must be an integer >= {minimum}")
    return value


def _nonempty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a nonempty string")
    return value


@dataclass(frozen=True)
class RainInflow:
    """One expected rain arrival: ``at`` second, ``pond`` and integer liters."""

    at: int
    pond: str
    liters: int

    def __post_init__(self):
        _int(self.at, "RainInflow.at")
        _nonempty_str(self.pond, "RainInflow.pond")
        _int(self.liters, "RainInflow.liters", minimum=1)


@dataclass(frozen=True)
class RainForecast:
    """One mutually exclusive rain-zone branch."""

    id: str
    inflows: tuple[RainInflow, ...]

    def __post_init__(self):
        _nonempty_str(self.id, "RainForecast.id")
        if not self.inflows:
            raise ValueError("RainForecast.inflows must not be empty")


@dataclass(frozen=True)
class RainShift:
    """One allowed extraction shift on one filter train.

    A shift is a half-open window ``[start, end)``; it connects the listed
    ponds and may take at most ``max_liters`` through a single work order.
    """

    id: str
    train_id: str
    start: int
    end: int
    ponds: tuple[str, ...]
    max_liters: int

    def __post_init__(self):
        _nonempty_str(self.id, "RainShift.id")
        _nonempty_str(self.train_id, "RainShift.train_id")
        _int(self.start, "RainShift.start")
        _int(self.end, "RainShift.end")
        if self.end < self.start:
            raise ValueError("RainShift.end must be >= start")
        if not self.ponds or any(not isinstance(p, str) or not p.strip() for p in self.ponds):
            raise ValueError("RainShift.ponds must be a nonempty tuple of pond names")
        _int(self.max_liters, "RainShift.max_liters", minimum=1)


def _coerce_inflow(value: Any) -> RainInflow:
    if isinstance(value, RainInflow):
        return value
    if isinstance(value, Mapping):
        return RainInflow(value["at"], value["pond"], value["liters"])
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)) and len(value) == 3:
        return RainInflow(*value)
    raise ValueError("rain inflow must be RainInflow, a mapping or an (at, pond, liters) tuple")


def coerce_forecast(value: Any) -> RainForecast:
    if isinstance(value, RainForecast):
        return value
    if isinstance(value, Mapping):
        inflows = tuple(_coerce_inflow(item) for item in value["inflows"])
        return RainForecast(value["id"], inflows)
    raise ValueError("forecast must be a RainForecast or a mapping with id and inflows")


def coerce_shift(value: Any) -> RainShift:
    if isinstance(value, RainShift):
        return value
    if isinstance(value, Mapping):
        ponds = tuple(value["ponds"])
        return RainShift(value["id"], value["train_id"], value["start"], value["end"],
                         ponds, value["max_liters"])
    raise ValueError("shift must be a RainShift or a mapping describing one")


def normalize_package(forecasts: Sequence[Any], shifts: Sequence[Any], zone_at: int):
    zone_at = _int(zone_at, "zone_at")
    fc = tuple(coerce_forecast(f) for f in forecasts)
    sh = tuple(coerce_shift(s) for s in shifts)
    if not fc:
        raise ValueError("at least one rain forecast is required")
    if not sh:
        raise ValueError("at least one extraction shift is required")
    forecast_ids = [f.id for f in fc]
    if len(set(forecast_ids)) != len(forecast_ids):
        raise ValueError("forecast ids must be unique")
    shift_ids = [s.id for s in sh]
    if len(set(shift_ids)) != len(shift_ids):
        raise ValueError("shift ids must be unique")
    return zone_at, fc, sh


# ---------------------------------------------------------------------------
# Planned usage and proven plan
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PlannedUsage:
    """One committed shift decision: take ``liters`` from ``pond``."""

    shift_id: str
    train_id: str
    start: int
    end: int
    pond: str
    liters: int
    branch_id: str | None = None  # None for a pre-zone common decision
    package_index: int = 0

    def key(self) -> str:
        return f"common:{self.shift_id}" if self.branch_id is None else f"{self.branch_id}:{self.shift_id}"


@dataclass(frozen=True)
class RainPlan:
    """A proven schedule.

    ``common`` holds the pre-zone decisions that must be identical in every
    branch.  ``branch_plans`` maps each forecast id to its post-zone usages.
    """

    zone_at: int
    common: tuple[PlannedUsage, ...]
    branch_plans: Mapping[str, tuple[PlannedUsage, ...]] = field(default_factory=dict)

    def all_usages(self) -> tuple[PlannedUsage, ...]:
        return self.common + tuple(u for usages in self.branch_plans.values() for u in usages)


# ---------------------------------------------------------------------------
# Pure feasibility proof
# ---------------------------------------------------------------------------


def _simulate(usages: Sequence[PlannedUsage], inflows: Sequence[RainInflow],
              *, capacities: Mapping[str, int], volumes: Mapping[str, int],
              trains: Mapping[str, Any]) -> tuple[str, ...]:
    """Return business reason codes when the schedule cannot protect the ponds."""
    reasons: list[str] = []
    vol = dict(volumes)
    by_train: dict[str, list[PlannedUsage]] = {}
    for usage in usages:
        by_train.setdefault(usage.train_id, []).append(usage)
        if usage.pond not in capacities or usage.pond not in vol:
            reasons.append("rain_unknown_pond")
            break
    for train_id, train_usages in by_train.items():
        train = trains.get(train_id)
        if train is None:
            reasons.append("rain_unknown_train")
            continue
        if getattr(train, "isolation", None) is not None:
            reasons.append("train_isolated")
        if getattr(train, "active_job", None) is not None:
            reasons.append("train_busy")
        ordered = sorted(train_usages, key=lambda u: (u.start, u.end, u.shift_id))
        for earlier, later in zip(ordered, ordered[1:]):
            # Half-open windows: touching endpoints (end == next start) are back-to-back.
            if earlier.start < later.end and later.start < earlier.end:
                reasons.append("rain_shift_overlap")
                break
        for usage in train_usages:
            if usage.liters > train.batch_capacity:
                reasons.append("batch_capacity_exceeded")
        total = sum(u.liters for u in train_usages)
        if train.used_liters + total > train.filter_capacity:
            reasons.append("filter_service_required")
    if reasons:
        return tuple(dict.fromkeys(reasons))

    events: list[tuple[int, int, str, str, int]] = []
    for usage in usages:
        events.append((usage.start, 1, "withdrawal", usage.pond, usage.liters))
    for inflow in inflows:
        events.append((inflow.at, 0, "inflow", inflow.pond, inflow.liters))
    # Same second: inflow (order 0) is booked before withdrawal (order 1).
    events.sort(key=lambda e: (e[0], e[1]))
    for _at, _order, kind, pond, liters in events:
        capacity = capacities[pond]
        if kind == "inflow":
            if liters > capacity - vol[pond]:
                return ("rain_inflow_capacity_shortage",)
            vol[pond] += liters
        else:
            if liters > vol[pond]:
                return ("rain_withdrawal_insufficient_volume",)
            vol[pond] -= liters
    return ()


def _decision_domain(shift: RainShift) -> list[tuple[str, int] | None]:
    decisions: list[tuple[str, int] | None] = [None]
    for pond in shift.ponds:
        for liters in range(1, shift.max_liters + 1):
            decisions.append((pond, liters))
    return decisions


def _make_usage(shift: RainShift, decision: tuple[str, int] | None,
                branch_id: str | None, package_index: int) -> PlannedUsage | None:
    if decision is None:
        return None
    pond, liters = decision
    return PlannedUsage(shift.id, shift.train_id, shift.start, shift.end, pond, liters,
                         branch_id=branch_id, package_index=package_index)


def _branch_vector(post_shifts: Sequence[RainShift], decisions: Sequence[tuple[str, int] | None]) -> tuple:
    """Canonical tie-break vector: prefer using earlier package shifts, then less water."""
    vector: list[tuple] = []
    for shift, decision in zip(post_shifts, decisions):
        if decision is None:
            vector.append((1, 0, 0, shift.id))
        else:
            pond_index = shift.ponds.index(decision[0])
            vector.append((0, pond_index, decision[1], shift.id))
    return tuple(vector)


def _solve_branch(forecast: RainForecast, common: Sequence[PlannedUsage],
                  post_shifts: Sequence[RainShift], *, capacities, volumes, trains):
    domains = [_decision_domain(s) for s in post_shifts]
    best_key = None
    best_usages: tuple[PlannedUsage, ...] | None = None
    best_vector = None
    for combo in product(*domains):
        usages = tuple(u for shift, decision in zip(post_shifts, combo)
                       if (u := _make_usage(shift, decision, forecast.id,
                                            post_shifts.index(shift))) is not None)
        reasons = _simulate(tuple(common) + usages, forecast.inflows,
                            capacities=capacities, volumes=volumes, trains=trains)
        if reasons:
            continue
        vector = _branch_vector(post_shifts, combo)
        key = (sum(u.liters for u in usages), len(usages), vector)
        if best_key is None or key < best_key:
            best_key = key
            best_usages = usages
            best_vector = vector
    if best_usages is None:
        return None
    return best_usages, best_vector


def plan_rain_protection(zone_at: int, forecasts: Sequence[RainForecast],
                         shifts: Sequence[RainShift], *,
                         capacities: Mapping[str, int], volumes: Mapping[str, int],
                         trains: Mapping[str, Any]) -> RainPlan:
    """Return the deterministic station-default feasible plan.

    Default policy is deferral: keep the pre-zone common decision empty when
    every branch can be handled after the zone is reported.  Among post-zone
    schedules, prefer the earliest listed shift that can do the job with the
    least water.  Raises ``OperationRejected`` when no common decision can
    protect every still-possible forecast.
    """
    zone_at, forecasts, shifts = normalize_package(forecasts, shifts, zone_at)
    pre = [s for s in shifts if s.start < zone_at]
    post = [s for s in shifts if s.start >= zone_at]
    pre_domains = [_decision_domain(s) for s in pre]

    best = None  # (global_key, RainPlan)
    for common_combo in product(*pre_domains):
        common = tuple(u for shift, decision in zip(pre, common_combo)
                       if (u := _make_usage(shift, decision, None, shifts.index(shift))) is not None)
        branch_plans: dict[str, tuple[PlannedUsage, ...]] = {}
        branch_vectors = []
        feasible = True
        for forecast in forecasts:
            solved = _solve_branch(forecast, common, post,
                                   capacities=capacities, volumes=volumes, trains=trains)
            if solved is None:
                feasible = False
                break
            usages, vector = solved
            branch_plans[forecast.id] = usages
            branch_vectors.append(vector)
        if not feasible:
            continue
        common_vector = _branch_vector(pre, common_combo)
        global_key = (len(common), sum(u.liters for u in common), common_vector,
                      tuple(branch_vectors))
        plan = RainPlan(zone_at=zone_at, common=common, branch_plans=branch_plans)
        if best is None or global_key < best[0]:
            best = (global_key, plan)
    if best is None:
        raise OperationRejected(
            "rain_forecast_unprotectable",
            "rain_common_decision_cannot_cover_every_forecast",
        )
    return best[1]


def evaluate_rain_plan(plan: RainPlan, zone_at: int, forecasts: Sequence[RainForecast],
                       shifts: Sequence[RainShift], *,
                       capacities: Mapping[str, int], volumes: Mapping[str, int],
                       trains: Mapping[str, Any]) -> tuple[str, ...]:
    """Validate a caller-supplied (or enumerated) plan against the live state."""
    zone_at, forecasts, shifts = normalize_package(forecasts, shifts, zone_at)
    shift_by_id = {s.id: s for s in shifts}
    forecast_ids = {f.id for f in forecasts}
    reasons: list[str] = []

    def check_usage(u: PlannedUsage, *, common: bool) -> None:
        shift = shift_by_id.get(u.shift_id)
        if shift is None:
            reasons.append("rain_unknown_shift")
            return
        if u.train_id != shift.train_id or u.start != shift.start or u.end != shift.end:
            reasons.append("rain_plan_shift_mismatch")
        if u.pond not in shift.ponds:
            reasons.append("rain_pond_not_connected")
        if not (1 <= u.liters <= shift.max_liters):
            reasons.append("rain_amount_outside_shift_limit")
        is_pre = shift.start < zone_at
        if common and not is_pre:
            reasons.append("rain_common_usage_on_post_zone_shift")
        if not common and is_pre:
            reasons.append("rain_branch_usage_on_pre_zone_shift")

    seen_common: set[str] = set()
    for u in plan.common:
        if u.branch_id is not None:
            reasons.append("rain_common_usage_has_branch")
        if u.shift_id in seen_common:
            reasons.append("rain_shift_used_twice")
        seen_common.add(u.shift_id)
        check_usage(u, common=True)
    if set(plan.branch_plans) != forecast_ids:
        reasons.append("rain_branch_plan_missing")
    for branch_id, usages in plan.branch_plans.items():
        if branch_id not in forecast_ids:
            reasons.append("rain_unknown_branch")
            continue
        seen: set[str] = set()
        for u in usages:
            if u.branch_id != branch_id:
                reasons.append("rain_branch_usage_wrong_scope")
            if u.shift_id in seen:
                reasons.append("rain_shift_used_twice")
            seen.add(u.shift_id)
            check_usage(u, common=False)
    if reasons:
        return tuple(dict.fromkeys(reasons))

    for forecast in forecasts:
        usages = tuple(plan.common) + tuple(plan.branch_plans.get(forecast.id, ()))
        sim_reasons = _simulate(usages, forecast.inflows,
                                capacities=capacities, volumes=volumes, trains=trains)
        if sim_reasons:
            return sim_reasons
    return ()


# ---------------------------------------------------------------------------
# Runtime commitment book (mutable state, guarded by StormwaterWorks' lock)
# ---------------------------------------------------------------------------


@dataclass
class UsageState:
    usage: PlannedUsage
    status: str = "planned"          # planned | dispatched | completed | aborted
    job_id: str | None = None
    started_at: int | None = None
    completed_at: int | None = None


@dataclass(frozen=True)
class UsageView:
    key: str
    shift_id: str
    train_id: str
    start: int
    end: int
    pond: str
    liters: int
    branch_id: str | None
    status: str
    job_id: str | None
    started_at: int | None
    completed_at: int | None


@dataclass(frozen=True)
class InflowCheck:
    at: int
    pond: str
    liters: int
    matched: bool
    stored: int | None
    overflow: int | None


@dataclass(frozen=True)
class UsageCheck:
    key: str
    train_id: str
    pond: str
    liters: int
    start: int
    status: str
    job_id: str | None
    work_order_status: str | None
    withdrawal_event: bool


@dataclass(frozen=True)
class RainVerification:
    fulfilled: bool
    at: int | None
    branch_id: str | None
    inflow_checks: tuple[InflowCheck, ...]
    usage_checks: tuple[UsageCheck, ...]
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class RainCommitmentView:
    id: str
    submitted_at: int
    zone_at: int
    stage: str
    branch_id: str | None
    zone_registered_at: int | None
    forecasts: tuple[RainForecast, ...]
    shifts: tuple[RainShift, ...]
    plan: RainPlan
    usages: tuple[UsageView, ...]
    verification: RainVerification | None = None


class RainBook:
    """Holds the single active rain commitment and guards real starts."""

    def __init__(self):
        self.active: "RainCommitmentState | None" = None

    # -- lifecycle -----------------------------------------------------------

    def open(self, *, commitment_id: str, submitted_at: int, zone_at: int,
             forecasts: Sequence[RainForecast], shifts: Sequence[RainShift],
             plan: RainPlan) -> "RainCommitmentState":
        name(commitment_id, "commitment_id")
        if self.active is not None:
            raise OperationRejected("rain_commitment_exists")
        state = RainCommitmentState(
            id=commitment_id, submitted_at=submitted_at, zone_at=zone_at,
            forecasts=tuple(forecasts), shifts=tuple(shifts), plan=plan,
        )
        for usage in plan.common:
            state.usages[usage.key()] = UsageState(usage)
        for usages in plan.branch_plans.values():
            for usage in usages:
                state.usages[usage.key()] = UsageState(usage)
        self.active = state
        return state

    def require_active(self) -> "RainCommitmentState":
        if self.active is None:
            raise OperationRejected("rain_commitment_not_found")
        return self.active

    def register_zone(self, state: "RainCommitmentState", branch_id: str, at: int,
                       *, capacities, volumes, trains) -> None:
        name(branch_id, "branch_id")
        if state.stage != "awaiting_zone":
            raise OperationRejected("rain_zone_already_registered")
        if branch_id not in {f.id for f in state.forecasts}:
            raise OperationRejected("rain_unknown_branch")
        if at < state.zone_at:
            raise OperationRejected("rain_zone_before_determination_time")
        # Every pre-zone common decision was due before the zone was reported and
        # must already exist as a real work order; its identity is preserved.
        missing = [u.shift_id for u in state.plan.common
                   if state.usages[u.key()].job_id is None]
        if missing:
            raise OperationRejected("rain_common_shift_not_dispatched", *missing)
        # Re-validate the still-open part of the selected branch against the
        # LIVE state.  Dispatched common withdrawals and filter consumption are
        # already reflected in pond volumes and train.used_liters.
        remaining: list[PlannedUsage] = []
        for usage in state.plan.common:
            if state.usages[usage.key()].status == "planned":
                remaining.append(usage)
        for usage in state.plan.branch_plans.get(branch_id, ()):
            if state.usages[usage.key()].status == "planned":
                remaining.append(usage)
        selected = next(f for f in state.forecasts if f.id == branch_id)
        reasons = _simulate(tuple(remaining), selected.inflows,
                            capacities=capacities, volumes=volumes, trains=trains)
        if reasons:
            raise OperationRejected("rain_plan_no_longer_feasible", *reasons)
        state.stage = "zoned"
        state.branch_id = branch_id
        state.zone_registered_at = at

    # -- guard for ordinary begin_* entries -----------------------------------

    def live_states(self, state: "RainCommitmentState") -> tuple[UsageState, ...]:
        if state.stage == "awaiting_zone":
            keys = [u.key() for u in state.plan.common]
        else:
            keys = [u.key() for u in state.plan.common]
            keys += [u.key() for u in state.plan.branch_plans.get(state.branch_id, ())]
        return tuple(state.usages[key] for key in keys if key in state.usages)

    def guard_start(self, state: "RainCommitmentState | None", train_id: str, liters: int,
                    at: int, *, pond: str | None, train: Any) -> str | None:
        """Check a real start against confirmed shifts.

        Returns the reservation key when this call IS the committed dispatch.
        Raises ``OperationRejected`` when the start would steal train occupancy
        or filter life promised to a pending confirmed shift.  Ordinary asset
        rules are evaluated by ``AssetBook`` first, so a train whose life is
        already exhausted still fails with the original code.
        """
        if state is None or state.stage not in ("awaiting_zone", "zoned"):
            return None
        pending = [st for st in self.live_states(state) if st.status == "planned"]
        # A committed shift withdraws raw pond water, so only a pond treatment
        # start can claim it; return reprocessing always goes through the
        # conflict checks below.
        matching = ([st for st in pending
                     if st.usage.train_id == train_id and st.usage.start == at]
                    if pond is not None else [])
        if matching:
            if len(matching) > 1:
                raise OperationRejected("rain_shift_ambiguous")
            target = matching[0].usage
            if pond is not None and pond != target.pond:
                raise OperationRejected("rain_shift_pond_mismatch", target.shift_id)
            if liters != target.liters:
                raise OperationRejected("rain_shift_amount_mismatch", target.shift_id)
            return target.key()

        same_train = [st for st in pending if st.usage.train_id == train_id]
        reasons: list[str] = []
        reserved_liters = sum(st.usage.liters for st in same_train)
        # The new start consumes liters now; pending confirmed dispatches will
        # consume their reserved liters afterwards.  Never spend the same media
        # twice across shifts.
        if train.used_liters + liters + reserved_liters > train.filter_capacity:
            reasons.append("rain_filter_life_reserved")
        for st in same_train:
            u = st.usage
            if u.start < at < u.end:
                reasons.append("rain_shift_time_overlap")
        if reasons:
            raise OperationRejected(*reasons)
        return None

    def mark_started(self, state: "RainCommitmentState", key: str | None,
                      job_id: str, at: int) -> None:
        if key is None:
            return
        usage_state = state.usages[key]
        usage_state.status = "dispatched"
        usage_state.job_id = job_id
        usage_state.started_at = at

    def mark_job(self, job_id: str, status: str, at: int) -> None:
        state = self.active
        if state is None:
            return
        for usage_state in state.usages.values():
            if usage_state.job_id == job_id:
                usage_state.status = status
                if status == "completed":
                    usage_state.completed_at = at

    # -- reconciliation against the inflow ledger ----------------------------

    def verify(self, state: "RainCommitmentState", ledger: Any, treatment: Any,
               *, at: int | None = None) -> RainVerification:
        reasons: list[str] = []
        if state.stage != "zoned" or state.branch_id is None:
            reasons.append("rain_zone_not_registered")
            return RainVerification(False, at, state.branch_id, (), (), tuple(reasons))
        forecast = next(f for f in state.forecasts if f.id == state.branch_id)
        history = ledger.history()
        inflow_events = [e for e in history if e.kind == "inflow"]

        inflow_checks: list[InflowCheck] = []
        used_events: set[int] = set()
        for expected in forecast.inflows:
            match_index = None
            for index, event in enumerate(inflow_events):
                if index in used_events:
                    continue
                if (event.at == expected.at and event.pond == expected.pond
                        and event.liters == expected.liters):
                    match_index = index
                    break
            if match_index is None:
                inflow_checks.append(InflowCheck(expected.at, expected.pond, expected.liters,
                                                False, None, None))
                reasons.append("rain_inflow_missing")
                continue
            used_events.add(match_index)
            event = inflow_events[match_index]
            ok = event.stored == expected.liters and event.overflow == 0
            inflow_checks.append(InflowCheck(event.at, event.pond, event.liters, True,
                                             event.stored, event.overflow))
            if not ok:
                reasons.append("rain_inflow_overflow")

        withdrawal_events = [e for e in history if e.kind == "treatment_withdrawal"]
        usage_checks: list[UsageCheck] = []
        for usage_state in self.live_states(state):
            u = usage_state.usage
            order = treatment.orders.get(usage_state.job_id) if usage_state.job_id else None
            withdrawal = any(e.at == u.start and e.pond == u.pond and e.liters == u.liters
                             for e in withdrawal_events)
            check = UsageCheck(u.key(), u.train_id, u.pond, u.liters, u.start,
                               usage_state.status, usage_state.job_id,
                               order.status if order else None, withdrawal)
            usage_checks.append(check)
            if usage_state.status != "completed" or order is None or order.status != "completed":
                reasons.append("rain_usage_not_completed")
            elif not withdrawal:
                reasons.append("rain_withdrawal_event_missing")
            elif order.train_id != u.train_id or order.source_kind != "pond" \
                    or order.source_id != u.pond or order.raw_liters != u.liters:
                reasons.append("rain_work_order_does_not_match_shift")

        fulfilled = not reasons
        if fulfilled:
            state.stage = "fulfilled"
        verification = RainVerification(fulfilled, at, state.branch_id,
                                        tuple(inflow_checks), tuple(usage_checks),
                                        tuple(dict.fromkeys(reasons)))
        state.verification = verification
        return verification

    # -- snapshot ------------------------------------------------------------

    def view(self, state: "RainCommitmentState") -> RainCommitmentView:
        usages = tuple(
            UsageView(st.usage.key(), st.usage.shift_id, st.usage.train_id,
                      st.usage.start, st.usage.end, st.usage.pond, st.usage.liters,
                      st.usage.branch_id, st.status, st.job_id,
                      st.started_at, st.completed_at)
            for key, st in state.usages.items()
        )
        return RainCommitmentView(
            id=state.id, submitted_at=state.submitted_at, zone_at=state.zone_at,
            stage=state.stage, branch_id=state.branch_id,
            zone_registered_at=state.zone_registered_at,
            forecasts=state.forecasts, shifts=state.shifts, plan=state.plan,
            usages=usages, verification=state.verification,
        )


@dataclass
class RainCommitmentState:
    id: str
    submitted_at: int
    zone_at: int
    forecasts: tuple[RainForecast, ...]
    shifts: tuple[RainShift, ...]
    plan: RainPlan
    stage: str = "awaiting_zone"
    branch_id: str | None = None
    zone_registered_at: int | None = None
    usages: dict[str, UsageState] = field(default_factory=dict)
    verification: RainVerification | None = None

