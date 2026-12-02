"""A complete local processing, customer delivery and recall shift."""

import json
from dataclasses import asdict
from stormwater import FacilityLedger
from .works import StormwaterWorks


def demonstration():
    raw = FacilityLedger({"north": 100, "south": 60}, period_seconds=100,
                         discharge_limit=20, sample_max_age_seconds=30)
    raw.inflow("north", 120, at=0)
    works = StormwaterWorks(raw, quality_max_age_seconds=60)
    works.register_train("filter-A", 60, 120, at=0)
    works.begin_treatment("work-1", "filter-A", "north", 60, at=1)
    works.finish_treatment("work-1", "batch-1", 50, at=2)
    works.record_quality("sample-1", "batch-1", 3, 5, at=3)
    works.request_water("parks", "Parks service", "irrigation", 40, 30, at=4)
    works.allocate_water("commit-1", "parks", "batch-1", 40, at=4)
    works.ship_water("delivery-1", "commit-1", 30, at=5)
    works.record_consumption("delivery-1", 10, at=6)
    works.hold_product("batch-1", "retained sample under investigation", at=7)
    works.acknowledge_recall("delivery-1", "Parks service", at=8)
    works.receive_return("returned-1", "delivery-1", 20, at=9)
    works.close_recall("delivery-1", at=10, exposure_reference="park-site-review-1")
    works.begin_reprocessing("work-2", "filter-A", "returned-1", 20, at=11)
    works.finish_treatment("work-2", "batch-2", 18, at=12)
    works.record_quality("sample-2", "batch-2", 2, 1, at=13)
    return {"balance": works.water_balance(), "demand": works.demand("parks", at=31),
            "recall": asdict(works.recall("delivery-1")),
            "events": [asdict(e) for e in works.history()]}


if __name__ == "__main__":
    print(json.dumps(demonstration(), indent=2))
