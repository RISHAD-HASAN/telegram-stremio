"""Usage counters: one update that rolls the day and month over and adds the bytes."""

from datetime import datetime, timezone

import pytest
from pymongo.errors import OperationFailure

from Backend import db


class Tokens:
    def __init__(self, doc, pipelines=True):
        self.doc, self.pipelines, self.calls = doc, pipelines, []

    async def find_one(self, _):
        return self.doc

    async def update_one(self, flt, update, **_):
        if isinstance(update, list) and not self.pipelines:
            raise OperationFailure("BSON field 'update.updates.u' is the wrong type 'array'", 14)
        self.calls.append(update)


@pytest.fixture
def tokens(monkeypatch):
    def use(doc, pipelines=True):
        col = Tokens(doc, pipelines)
        monkeypatch.setattr(db, "dbs", {"tracking": {"api_tokens": col}})
        monkeypatch.setattr(db, "_warned_no_pipeline_updates", False, raising=False)
        return col
    return use


async def test_one_update_carries_rollover_and_bytes(tokens):
    col = tokens({"token": "t"})
    now = datetime.now(timezone.utc)

    await db.update_token_usage("t", 50)

    assert len(col.calls) == 1 and isinstance(col.calls[0], list)
    fields = col.calls[0][0]["$set"]
    assert fields["usage.daily"]["date"] == {"$literal": now.strftime("%Y-%m-%d")}
    assert fields["usage.monthly"]["month"] == {"$literal": now.strftime("%Y-%m")}
    assert fields["usage.total_bytes"]["$add"][1] == 50


async def test_old_mongodb_still_counts(tokens):
    col = tokens({"token": "t", "usage": {"daily": {"date": "2020-01-01", "bytes": 9},
                                          "monthly": {"month": datetime.now(timezone.utc).strftime("%Y-%m"), "bytes": 9}}},
                 pipelines=False)

    await db.update_token_usage("t", 50)

    resets = [c["$set"] for c in col.calls if "$set" in c]
    assert [list(r) for r in resets] == [["usage.daily"]]          # the day is old, the month is current
    assert col.calls[-1] == {"$inc": {"usage.total_bytes": 50, "usage.daily.bytes": 50, "usage.monthly.bytes": 50}}
