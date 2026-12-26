import json
from collections import Counter
from datetime import date, timedelta
from decimal import Decimal

import pytest

from finny import live
from finny.market import LIVE_START, Market, midnight_ms


@pytest.fixture(scope="module")
def small() -> Market:
    return Market(lines_per_day=2_000)


class Recorder:
    """Stands in for Kafka, and can fail like a crash after a number of messages."""

    def __init__(self, crash_after=None):
        self.messages, self.crash_after = [], crash_after

    def send(self, topic, key, value):
        if len(self.messages) == self.crash_after:
            raise RuntimeError("crash")
        self.messages.append((topic, value))

    def flush(self):
        pass


def ticking_clock():
    """A clock that moves 10 ms per call, so that progress is saved without waiting."""
    now = [0.0]

    def clock():
        now[0] += 0.01
        return now[0]

    return clock


def publish(market, root, sender, max_days):
    live.run(market, root, sender, speed=0, max_days=max_days, clock=ticking_clock())


def valid_ids(messages, contracts):
    ids = Counter()
    for topic, value in messages:
        if isinstance(value, dict) and not contracts[topic].violations(value):
            ids[topic, value.get("event_id") or value["review_id"]] += 1
    return ids


def test_every_event_is_published_once_apart_from_planned_faults(small, loaded):
    schedule = live.Schedule(small)
    window = [LIVE_START + timedelta(days=n) for n in range(live.MAX_DELAY_DAYS + 2)]
    published = [p for day in window for p in schedule.plan(day)]
    kinds = Counter(p.kind for p in published)
    assert min(kinds[k] for k in ("late", "duplicate", "broken")) > 0
    # By now all late records of the first day have arrived.
    start, end = midnight_ms(LIVE_START), midnight_ms(LIVE_START + timedelta(days=1))
    sent = Counter(
        p.value["event_id"]
        for p in published
        if p.topic == "sales_line"
        and p.kind in ("normal", "late")
        and start <= p.value["event_time"].timestamp() * 1000 < end
    )
    expected = small.day(LIVE_START).sales["event_id"].to_pylist()
    assert sent == Counter(expected)


def test_every_broken_record_breaks_its_contract(small, loaded):
    plan = live.Schedule(small).plan(LIVE_START)
    for item in plan:
        if isinstance(item.value, bytes):
            assert item.kind == "broken"
        else:
            broken = bool(loaded[item.topic].violations(item.value))
            assert broken == (item.kind == "broken"), item


def test_a_crash_loses_nothing(small, loaded, tmp_path):
    complete = Recorder()
    publish(small, tmp_path / "a", complete, 2)

    crashed = Recorder(crash_after=1_500)
    with pytest.raises(RuntimeError, match="crash"):
        publish(small, tmp_path / "b", crashed, 2)
    resumed = Recorder()
    publish(small, tmp_path / "b", resumed, 2)

    after_crash = valid_ids(crashed.messages + resumed.messages, loaded)
    assert after_crash.keys() == valid_ids(complete.messages, loaded).keys()
    # It resumed from a saved position instead of starting again.
    assert 0 < len(crashed.messages) + len(resumed.messages) - len(complete.messages) < 200


def test_speed_controls_the_wait(small, tmp_path):
    now = [0.0]
    live.run(
        small,
        tmp_path,
        Recorder(),
        speed=3600,
        max_days=1,
        clock=lambda: now[0],
        sleep=lambda seconds: now.__setitem__(0, now[0] + seconds),
    )
    # One day at 3,600 times real speed takes 24 seconds.
    assert now[0] == pytest.approx(24, abs=0.5)


def test_answer_key_for_a_live_day_matches_the_events(small, loaded, tmp_path):
    publish(small, tmp_path, Recorder(), 1)
    key = json.loads((tmp_path / f"answer_key/live/{LIVE_START}.json").read_text())
    revenue = sum(
        s["unit_price"] * s["quantity"] * (-1 if s["line_type"] == "return" else 1)
        for s in small.day(LIVE_START).sales.to_pylist()
    )
    assert Decimal(key["revenue"]) == revenue
    assert (tmp_path / "landing/product_list" / f"date={LIVE_START}").exists()


def test_late_injection_uses_new_ids(small):
    day = date(2026, 10, 2)
    known = set(small.day(day).sales["event_id"].to_pylist())
    extra = live.new_sales(small, day, 5)
    assert len(extra) == 5
    assert not known & {p.value["event_id"] for p in extra}
