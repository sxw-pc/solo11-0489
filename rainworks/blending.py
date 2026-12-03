"""One-level blending of ordinary product batches and lab blend-assessment evidence.

A blend batch has its own batch id and a fixed recipe naming the two ordinary
treatment product batches and the liters pumped from each. Only one level of
blending is supported, so blend batches can never serve as blend sources.

Before the blended container receives its own direct analysis, a numbered lab
blend-assessment report may back a release. Each report row is one jointly
possible set of source readings; rows may never be picked individually or
averaged into a fabricated container analysis. Two credential routes exist:

* ``joint`` keeps the pairing inside each row and takes the largest weighted
  reading over all rows, so a report can prove a correlated case is impossible.
* ``bounds`` uses only each source's independent maximum across all rows and
  therefore stays valid without any cross-batch correlation guarantee.

Weighting uses exact fractions; limits are compared against the exact value.
"""

from dataclasses import dataclass
from fractions import Fraction

from .errors import OperationRejected, moment, name, positive
from .quality import LIMITS


CREDENTIAL_MODES = ("joint", "bounds")


@dataclass(frozen=True)
class BlendBatch:
    id: str
    sources: tuple
    liters: int
    at: int

    @property
    def source_ids(self):
        return tuple(item[0] for item in self.sources)


@dataclass(frozen=True)
class BlendReport:
    id: str
    blend_id: str
    sampled_at: int
    rows: tuple
    weighted: bool
    withdrawn_at: int | None = None
    sequence: int = 0


@dataclass(frozen=True)
class BlendCredential:
    """The actual basis a release used, exact enough to re-derive the decision."""
    mode: str
    report_id: str
    blend_id: str
    purpose: str
    sampled_at: int
    weighted: bool
    limits: tuple
    sequence: int


class BlendBook:
    def __init__(self, max_age):
        self.max_age = positive(max_age, "quality_max_age")
        self.blends = {}
        self.reports = {}
        self._sequence = 0

    def register_blend(self, blend_id, sources, at):
        name(blend_id, "blend_id")
        moment(at)
        if blend_id in self.blends:
            raise OperationRejected("batch_exists")
        prepared = tuple((name(batch_id, "source_batch_id"), positive(liters, "liters"))
                         for batch_id, liters in sources)
        if len(prepared) != 2:
            raise ValueError("a blend must draw from exactly two source batches")
        if prepared[0][0] == prepared[1][0]:
            raise OperationRejected("blend_sources_must_differ")
        total = sum(liters for _, liters in prepared)
        blend = BlendBatch(blend_id, prepared, total, at)
        self.blends[blend_id] = blend
        return blend

    def register_report(self, report_id, blend_id, sampled_at, rows, *, weighted=True):
        name(report_id, "report_id")
        moment(sampled_at)
        blend = self.blends[blend_id]
        if report_id in self.reports:
            raise OperationRejected("report_exists")
        if type(weighted) is not bool:
            raise ValueError("weighted must be a boolean")
        if not weighted:
            raise OperationRejected("weighted_blending_not_confirmed")
        normalized = tuple(self._normalize_row(blend, row) for row in rows)
        if not normalized:
            raise ValueError("a blend report must contain at least one row")
        self._sequence += 1
        report = BlendReport(report_id, blend_id, sampled_at, normalized,
                             weighted, None, self._sequence)
        self.reports[report_id] = report
        return report

    def _normalize_row(self, blend, row):
        readings = []
        for source_id, pumped in blend.sources:
            if not isinstance(row, dict) or source_id not in row:
                raise OperationRejected("blend_report_row_incomplete")
            turbidity, bacteria = row[source_id]
            if any(type(x) is not int or x < 0 for x in (turbidity, bacteria)):
                raise ValueError("analytical quantities must be nonnegative integers")
            readings.append((source_id, turbidity, bacteria))
        return tuple(readings)

    def withdraw_report(self, report_id, at):
        moment(at)
        report = self.reports[report_id]
        if report.withdrawn_at is not None:
            raise OperationRejected("report_already_withdrawn")
        withdrawn = BlendReport(report.id, report.blend_id, report.sampled_at, report.rows,
                                report.weighted, at, report.sequence)
        self.reports[report_id] = withdrawn
        return withdrawn

    def latest_open_report(self, blend_id, at):
        candidates = [report for report in self.reports.values()
                      if report.blend_id == blend_id
                      and report.withdrawn_at is None
                      and report.sampled_at <= at]
        if not candidates:
            return None
        return max(candidates, key=lambda report: (report.sampled_at, report.sequence))

    def credential(self, blend_id, purpose, at, mode):
        """Return a signable credential or raise the same reason codes as a sample check."""
        if purpose not in LIMITS:
            raise ValueError("unknown reuse purpose")
        if mode not in CREDENTIAL_MODES:
            raise ValueError("basis must be 'joint' or 'bounds'")
        blend = self.blends[blend_id]
        report = self.latest_open_report(blend_id, at)
        if report is None:
            raise OperationRejected("blend_report_required")
        if at - report.sampled_at > self.max_age:
            raise OperationRejected("blend_report_expired")
        bounds = self._bounds(blend, report, mode)
        turbidity_limit, bacteria_limit = LIMITS[purpose]
        if bounds[0] > turbidity_limit or bounds[1] > bacteria_limit:
            raise OperationRejected("quality_not_suitable")
        self._sequence += 1
        return BlendCredential(mode, report.id, blend_id, purpose, report.sampled_at,
                               report.weighted, bounds, self._sequence)

    def _bounds(self, blend, report, mode):
        total = Fraction(blend.liters)
        weights = {source_id: Fraction(liters) / total for source_id, liters in blend.sources}

        def weighted(row, index):
            # index 1 is turbidity, index 2 is bacteria in a normalized row tuple
            return sum(weights[item[0]] * item[index] for item in row)

        if mode == "joint":
            # Every row is a jointly possible state; the blend could carry the
            # largest weighted value among them, so that is what must pass.
            return (max(weighted(row, 1) for row in report.rows),
                    max(weighted(row, 2) for row in report.rows))

        independent = {}
        for source_id, _pumped in blend.sources:
            source_rows = [next(item for item in row if item[0] == source_id)
                           for row in report.rows]
            independent[source_id] = (max(item[1] for item in source_rows),
                                      max(item[2] for item in source_rows))
        return (sum(weights[source_id] * independent[source_id][0]
                    for source_id, _pumped in blend.sources),
                sum(weights[source_id] * independent[source_id][1]
                    for source_id, _pumped in blend.sources))
