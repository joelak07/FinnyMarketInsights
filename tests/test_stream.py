"""Spark tests on temporary tables: docker compose run --rm spark-test -m spark"""

import io
import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

pytest.importorskip("pyspark")

import fastavro  # noqa: E402

from finny import contracts, lake, live, stream  # noqa: E402
from finny.metrics import StreamMetrics  # noqa: E402

pytestmark = pytest.mark.spark

KAFKA = "key BINARY, value BINARY, topic STRING, partition INT, offset BIGINT, timestamp TIMESTAMP"
DAY = date(2026, 10, 1)


@pytest.fixture(scope="session")
def spark():
    session = lake.session()
    yield session
    session.stop()


def encode(schema: dict, record: dict, schema_id: int = 1) -> bytes:
    body = io.BytesIO()
    fastavro.schemaless_writer(body, fastavro.parse_schema(schema), record)
    return b"\x00" + schema_id.to_bytes(4, "big") + body.getvalue()


def kafka_batch(spark, values: list[bytes], first_offset: int = 0):
    received = datetime(2026, 12, 27, 12, tzinfo=UTC)
    rows = [
        (b"k", bytearray(value), "t", 0, first_offset + n, received)
        for n, value in enumerate(values)
    ]
    return spark.createDataFrame(rows, KAFKA)


def lookup_for(contract):
    def lookup(schema_id):
        return (contract.avro_json, "") if schema_id == 1 else ("", f"schema {schema_id} unknown")

    return lookup


@pytest.fixture
def sales(market):
    return market.day(DAY).sales.slice(0, 20).to_pylist()


@pytest.fixture
def tables(spark, loaded, tmp_path):
    made = lake.Tables(loaded["sales_line"], tmp_path)
    made.create(spark)
    # balance() only counts finished batches. Pretend Spark has finished all of them.
    (made.checkpoint / "commits").mkdir(parents=True)
    (made.checkpoint / "commits" / "99").touch()
    return made


class Crash(Exception):
    pass


def crash_after(step):
    def after(done):
        if done == step:
            raise Crash

    return after


def totals(spark, tables):
    days, problems = lake.balance(spark, tables)
    assert problems + lake.repeated_keys(spark, tables) == []
    names = ("raw", "clean", "duplicates", "quarantine")
    return tuple(sum(day[name] for day in days) for name in names)


@pytest.mark.parametrize("step", ["raw", "clean", "duplicates", "quarantine"])
def test_a_repeated_batch_changes_nothing(spark, tables, sales, step):
    contract = tables.contract
    good = [encode(contract.avro_schema, r) for r in sales]
    first = kafka_batch(spark, good[:10])
    # Five new, one repeated inside the batch, two repeated from the batch before, two broken.
    second = kafka_batch(
        spark, [*good[10:15], good[10], *good[:2], b"not avro", good[0][:9]], first_offset=10
    )
    lookup = lookup_for(contract)
    stream.process(first, 0, tables, "query", lookup)
    with pytest.raises(Crash):
        stream.process(second, 1, tables, "query", lookup, crash_after(step))
    stream.process(second, 1, tables, "query", lookup)
    stream.process(second, 1, tables, "query", lookup)
    assert totals(spark, tables) == (20, 15, 3, 2)

    fields = [f["name"] for f in contract.fields]
    saved = {r.event_id: r.asDict() for r in tables.read(spark, "clean").select(fields).collect()}
    for record in sales[:15]:
        row = saved[record["event_id"]]
        assert row.pop("event_time").replace(tzinfo=UTC) == record["event_time"]
        assert row == {k: v for k, v in record.items() if k != "event_time"}


def test_a_late_sale_is_filed_under_the_day_it_happened(spark, tables, sales):
    late = {**sales[0], "event_id": "late", "event_time": sales[0]["event_time"] - timedelta(3)}
    values = [encode(tables.contract.avro_schema, r) for r in (sales[1], late)]
    stream.process(kafka_batch(spark, values), 0, tables, "query", lookup_for(tables.contract))
    rows = tables.read(spark, "clean").where("event_id = 'late'").collect()
    assert [r.event_date for r in rows] == [DAY - timedelta(3)]


def test_a_new_checkpoint_does_not_make_delta_skip_new_data(spark, tables, sales):
    values = [encode(tables.contract.avro_schema, r) for r in sales[:4]]
    lookup = lookup_for(tables.contract)
    stream.process(kafka_batch(spark, values[:2]), 0, tables, "old query", lookup)
    stream.process(kafka_batch(spark, values[2:], first_offset=2), 0, tables, "new query", lookup)
    assert totals(spark, tables) == (4, 4, 0, 0)


def test_unreadable_messages_are_quarantined_unchanged(spark, tables, sales):
    good = encode(tables.contract.avro_schema, sales[0])
    values = [b"", b"\x00", b"not avro at all", good[:12], b"\x00\x00\x00\x00\x07" + good[5:]]
    stream.process(kafka_batch(spark, values), 0, tables, "query", lookup_for(tables.contract))
    rows = tables.read(spark, "quarantine").orderBy("kafka_offset").collect()
    assert [bytes(r.value) for r in rows] == values
    header = "unreadable: not in the registry's Avro format"
    assert [r.reasons for r in rows] == [
        [header],
        [header],
        [header],
        ["unreadable: does not match its schema"],
        ["schema 7 unknown"],
    ]


def test_messages_from_two_schema_versions_share_a_batch(spark, tmp_path, loaded, sales):
    old = loaded["sales_line"]
    spec = json.loads(json.dumps(old.spec))
    spec["schema"][0]["properties"].append({"name": "coupon", "logicalType": "string"})
    new = contracts.Contract(spec)
    lake.Tables(old, tmp_path).create(spark)  # The table is older than the contract.
    tables = lake.Tables(new, tmp_path)
    schemas = {1: old.avro_json, 2: new.avro_json}
    values = [
        encode(old.avro_schema, sales[0], 1),
        encode(new.avro_schema, {**sales[1], "coupon": "TEN"}, 2),
    ]
    stream.process(kafka_batch(spark, values), 0, tables, "query", lambda i: (schemas[i], ""))
    rows = tables.read(spark, "clean").collect()
    assert {r.event_id: r.coupon for r in rows} == {
        sales[0]["event_id"]: None,
        sales[1]["event_id"]: "TEN",
    }


@pytest.mark.parametrize("topic", ["sales_line", "product_review", "price_change"])
def test_spark_and_python_give_the_same_reasons(spark, loaded, market, topic):
    """The checks are generated twice from one contract, so they must agree."""
    contract = loaded[topic]
    day = date(2026, 10, 2)
    events = {
        "sales_line": market.day(day).sales,
        "product_review": market.day(day).reviews,
        "price_change": market.day(date(2026, 3, 1)).prices,
    }[topic]
    base = events.slice(0, 1).to_pylist()[0]
    bad_values = {
        "string": ["", " \t\n\u00a0", "x" * 2001, "P00001\n", "S1", "USD", "it's"],
        "integer": [-1, 0, 1, 5, 6, 100, 101],
        "number": [Decimal("-0.01"), Decimal("0.00"), Decimal("0.01")],
        "timestamp": [datetime(1970, 1, 1, tzinfo=UTC)],
        "boolean": [True, False],
    }
    key = contract.key[0]
    records = [base] + [
        {**base, field["name"]: value}
        for field in contract.fields
        if field["name"] != key
        for value in bad_values[field["logicalType"]]
    ]
    values = [encode(contract.avro_schema, r) for r in records]
    raw = kafka_batch(spark, values).withColumnRenamed("offset", "kafka_offset")
    rows = stream.check(raw, contract, lookup_for(contract)).orderBy("kafka_offset").collect()
    assert [r.reasons for r in rows] == [contract.violations(r) for r in records]
    assert rows[0].reasons == []


def test_every_planted_broken_record_is_caught(spark, tables, market):
    broken = [item.value for item in live.broken_records(market, DAY, 40)]
    values = [v if isinstance(v, bytes) else encode(tables.contract.avro_schema, v) for v in broken]
    stream.process(kafka_batch(spark, values), 0, tables, "query", lookup_for(tables.contract))
    assert totals(spark, tables) == (40, 0, 0, 40)


def test_the_measurements_continue_after_a_restart(spark, tables, sales):
    contract = tables.contract
    good = [encode(contract.avro_schema, r) for r in sales[:6]]
    negative = encode(contract.avro_schema, {**sales[6], "quantity": -1})
    lookup = lookup_for(contract)

    def measured(metrics):
        found = {}
        for family in metrics.collect():
            for sample in family.samples:
                labels = (sample.labels.get("layer"), sample.labels.get("reason"))
                found[(sample.name, *filter(None, labels))] = sample.value
        return found

    before = StreamMetrics()
    before.start(contract, {}, {})
    # The first batch of a new topic can be empty.
    stream.process(kafka_batch(spark, []), 0, tables, "query", lookup, metrics=before)
    values = [*good[:4], good[0], b"not avro", negative]
    stream.process(kafka_batch(spark, values), 1, tables, "query", lookup, metrics=before)
    first = measured(before)
    layers = ("raw", "clean", "duplicates", "quarantine")
    assert [first["finny_records_total", layer] for layer in layers] == [7, 4, 1, 2]
    broken = {k[1]: n for k, n in first.items() if k[0] == "finny_broken_records_total" and n}
    assert broken.pop("unreadable") == 1
    assert [name.split(":")[0] for name in broken] == ["quantity"]
    assert first["finny_allowed_delay_seconds",] == contract.latency_seconds

    after = StreamMetrics()  # What a restarted stream does.
    records, quarantine, newest = lake.finished_totals(spark, tables)
    after.start(contract, records, stream._by_reason(quarantine), newest)
    second = measured(after)
    # Without this, nobody would notice that the generator is down as well.
    last_message = ("finny_last_message_timestamp_seconds",)
    assert second[last_message] == first[last_message]
    assert {k: n for k, n in second.items() if k[0].endswith("_total")} == {
        k: n for k, n in first.items() if k[0].endswith("_total")
    }
    stream.process(
        kafka_batch(spark, good[4:], first_offset=7), 2, tables, "query", lookup, metrics=after
    )
    third = measured(after)
    assert [third["finny_records_total", layer] for layer in layers] == [9, 6, 1, 2]
