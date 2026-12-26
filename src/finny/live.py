"""Publish the market to Kafka day by day, including realistic faults.

The plan for a day is a pure function of the seed and the date. After a restart the
stream continues from its last confirmed position. Anything sent after that position
is sent again with the same IDs, so readers can remove the repeats.
"""

from __future__ import annotations

import json
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import numpy as np

from finny.contracts import Contract
from finny.history import day_totals, write_product_list
from finny.market import LIVE_START, Market, midnight_ms

DUPLICATE_RATE = 0.005
LATE_RATE = 0.01
BROKEN_RATE = 0.005
MAX_DELAY_DAYS = 3
SAVE_EVERY_SECONDS = 1.0

_FAULTS = 100
_HOUR_MS = 3_600_000
_TOPICS = {"sales": "sales_line", "reviews": "product_review", "prices": "price_change"}
_KEY_FIELD = {
    "sales_line": "store_id",
    "product_review": "product_id",
    "price_change": "product_id",
}


@dataclass(frozen=True)
class Planned:
    publish_ms: int
    topic: str
    key: str
    kind: str  # normal, late, duplicate or broken
    value: dict[str, Any] | bytes


class Sender(Protocol):
    def send(self, topic: str, key: str, value: dict[str, Any] | bytes) -> None: ...
    def flush(self) -> None: ...


def break_record(rng: np.random.Generator, topic: str, record: dict[str, Any]) -> dict | bytes:
    """Return a copy that breaks its contract, with an ID of its own."""
    if rng.random() < 0.25:
        return b"not avro " + rng.bytes(12)
    id_field = "review_id" if topic == "product_review" else "event_id"
    broken = {**record, id_field: rng.bytes(16).hex()}
    changes = {
        "sales_line": [{"unit_price": -record.get("unit_price", 1)}, {"line_type": "swap"}],
        "product_review": [{"rating": 9}, {"review_text": ""}],
        "price_change": [{"currency": "EUR"}, {"product_id": "unknown"}],
    }[topic]
    return broken | changes[rng.integers(len(changes))]


def _source_day(market: Market, day: date) -> list[Planned]:
    """Everything that happened on a day, with the time each record is published."""
    rng = np.random.default_rng([market.seed, _FAULTS, day.toordinal()])
    events = market.day(day)
    planned = []
    for attribute, topic in _TOPICS.items():
        records = getattr(events, attribute).to_pylist()
        chance = rng.random((len(records), 3))
        for record, (late, duplicate, broken) in zip(records, chance, strict=True):
            happened = round(record["event_time"].timestamp() * 1000)
            key = record[_KEY_FIELD[topic]]
            is_late = late < LATE_RATE
            delay = int(rng.integers(_HOUR_MS, MAX_DELAY_DAYS * 24 * _HOUR_MS)) if is_late else 0
            sent = happened + delay
            planned.append(Planned(sent, topic, key, "late" if is_late else "normal", record))
            if duplicate < DUPLICATE_RATE:
                again = sent + int(rng.integers(1_000, 600_000))
                planned.append(Planned(again, topic, key, "duplicate", record))
            if broken < BROKEN_RATE:
                bad = break_record(rng, topic, record)
                planned.append(Planned(sent, topic, key, "broken", bad))
    return planned


class Schedule:
    """Works out what is published on each day. Late records come from earlier days."""

    def __init__(self, market: Market, first_day: date = LIVE_START):
        self.market = market
        self.first_day = first_day
        self._days: dict[date, list[Planned]] = {}

    def plan(self, day: date) -> list[Planned]:
        # One extra day, because a late record can also have a duplicate after midnight.
        sources = [day - timedelta(days=n) for n in range(MAX_DELAY_DAYS + 1, -1, -1)]
        sources = [source for source in sources if source >= self.first_day]
        self._days = {
            source: self._days.get(source) or _source_day(self.market, source) for source in sources
        }
        start, end = midnight_ms(day), midnight_ms(day + timedelta(days=1))
        due = [p for source in sources for p in self._days[source] if start <= p.publish_ms < end]
        return sorted(due, key=lambda p: p.publish_ms)


@dataclass
class Position:
    day: date
    sent: int = 0

    @staticmethod
    def load(path: Path) -> Position:
        if not path.exists():
            return Position(LIVE_START)
        saved = json.loads(path.read_text(encoding="utf-8"))
        return Position(date.fromisoformat(saved["day"]), saved["sent"])

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Replacing the file in one step means a crash can't leave half of it.
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps({"day": str(self.day), "sent": self.sent}), "utf-8")
        temporary.replace(path)


def position_path(root: Path) -> Path:
    return root / "state" / "live.json"


def run(
    market: Market,
    root: Path,
    sender: Sender,
    speed: float = 60.0,
    max_days: int | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Publish from the saved position. Speed is simulated seconds per real second.

    A speed of 0 sends everything as fast as possible.
    """
    path = position_path(root)
    position = Position.load(path)
    schedule = Schedule(market)
    finished = 0
    while max_days is None or finished < max_days:
        write_product_list(market, root, position.day)
        plan = schedule.plan(position.day)
        remaining = plan[position.sent :]
        began = last_save = clock()
        origin = midnight_ms(position.day)
        if position.sent and remaining:
            origin = remaining[0].publish_ms
        try:
            for item in remaining:
                if speed:
                    wait = (item.publish_ms - origin) / 1000 / speed - (clock() - began)
                    if wait > 0:
                        sleep(wait)
                sender.send(item.topic, item.key, item.value)
                position.sent += 1
                if clock() - last_save >= SAVE_EVERY_SECONDS:
                    sender.flush()
                    position.save(path)
                    last_save = clock()
        except KeyboardInterrupt:
            sender.flush()
            position.save(path)
            raise
        sender.flush()
        _write_day_key(market, root, position.day, plan)
        print(f"{position.day}: day complete, {len(plan):,} messages", flush=True)
        position = Position(position.day + timedelta(days=1))
        position.save(path)
        finished += 1


def _write_day_key(market: Market, root: Path, day: date, plan: list[Planned]) -> None:
    key = day_totals(market, day, market.day(day).sales)
    key["published"] = {
        topic: dict(sorted(Counter(p.kind for p in plan if p.topic == topic).items()))
        for topic in _TOPICS.values()
    }
    path = root / "answer_key" / "live" / f"{day}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(key, default=str, indent=1), encoding="utf-8")


# Faults sent on demand, for demos ------------------------------------------------


def broken_records(market: Market, day: date, count: int) -> list[Planned]:
    rng = np.random.default_rng()
    records = market.day(day).sales.to_pylist()[:count]
    return [
        Planned(0, "sales_line", r["store_id"], "broken", break_record(rng, "sales_line", r))
        for r in records
    ]


def repeated_day(market: Market, day: date, retailer_id: str) -> list[Planned]:
    own = market.store_ids[market.store_retailer == market.retailer_ids.index(retailer_id)]
    return [
        Planned(0, "sales_line", r["store_id"], "duplicate", r)
        for r in market.day(day).sales.to_pylist()
        if r["store_id"] in own
    ]


def new_sales(
    market: Market, day: date, count: int, product_id: str | None = None
) -> list[Planned]:
    """Sales that are not in the answer key: extra late ones, or ones for an unknown product."""
    rng = np.random.default_rng()
    planned = []
    for record in market.day(day).sales.to_pylist()[:count]:
        extra = {**record, "event_id": rng.bytes(16).hex(), "line_type": "sale"}
        if product_id:
            extra["product_id"] = product_id
        planned.append(Planned(0, "sales_line", record["store_id"], "late", extra))
    return planned


def breaking_schema(contract: Contract) -> str:
    """The contract's schema with a new required field, which old messages don't have."""
    schema = json.loads(contract.avro_json)
    schema["fields"].append({"name": "cashier_id", "type": "string"})
    return json.dumps(schema)


def log_injection(root: Path, name: str, day: date, items: list[Planned]) -> None:
    path = root / "answer_key" / "injected.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "sent_at": datetime.now(UTC),
        "fault": name,
        "event_day": day,
        "records": [i.value if isinstance(i.value, dict) else "unreadable bytes" for i in items],
    }
    with path.open("a", encoding="utf-8") as file:
        file.write(json.dumps(entry, default=str) + "\n")
