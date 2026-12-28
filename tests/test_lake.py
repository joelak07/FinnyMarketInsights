"""Compare the real lake with the answer key: docker compose run --rm spark-test -m lake

Stop the generator and let Spark catch up first.
"""

import json
from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import Decimal
from os import environ
from pathlib import Path

import pytest

pytest.importorskip("pyspark")

from pyspark.sql import functions as F  # noqa: E402

from finny import lake, live  # noqa: E402

pytestmark = pytest.mark.lake

DATA = Path(environ.get("FINNY_DATA", "data"))


@pytest.fixture(scope="module")
def spark():
    session = lake.session()
    yield session
    session.stop()


def test_nothing_is_lost_or_counted_twice(spark, loaded):
    for contract in loaded.values():
        if contract.is_topic:
            tables = lake.Tables(contract)
            _, problems = lake.balance(spark, tables)
            assert problems + lake.repeated_keys(spark, tables) == []


def test_clean_sales_match_the_answer_key(spark, loaded):
    lines, revenue = Counter(), defaultdict(Decimal)
    # Injected sales are real to the pipeline, but the generator's key doesn't include them.
    log = DATA / "answer_key" / "injected.jsonl"
    for entry in map(json.loads, log.read_text("utf-8").splitlines() if log.exists() else []):
        if entry["fault"] in ("late", "unknown-product"):
            for record in entry["records"]:
                lines[entry["event_day"]] += 1
                revenue[entry["event_day"]] += Decimal(record["unit_price"]) * record["quantity"]

    # A day is complete once its late records, and their duplicates, have been published.
    today = live.Position.load(live.position_path(DATA)).day
    complete = today - timedelta(days=live.MAX_DELAY_DAYS + 2)
    expected = {}
    for path in sorted((DATA / "answer_key" / "live").glob("*.json")):
        if date.fromisoformat(path.stem) <= complete:
            key = json.loads(path.read_text("utf-8"))
            expected[path.stem] = (
                key["sales_lines"] + lines[path.stem],
                Decimal(key["revenue"]) + revenue[path.stem],
            )
    assert expected, "No live day is complete yet"

    rows = (
        lake.Tables(loaded["sales_line"])
        .read(spark, "clean")
        .selectExpr(
            "event_date", "IF(line_type = 'sale', 1, -1) * quantity * unit_price AS revenue"
        )
        .groupBy("event_date")
        .agg(F.count("*").alias("lines"), F.sum("revenue").alias("revenue"))
    )
    found = {str(r["event_date"]): (r["lines"], r["revenue"]) for r in rows.collect()}
    assert {day: found.get(day) for day in expected} == expected
    print(f"{len(expected)} days match the answer key")
