"""The parts of the stream's measurements that don't need Spark."""

import pytest

pytest.importorskip("prometheus_client")

from finny import metrics  # noqa: E402


class Query:
    def __init__(self, name, read, newest, rows=10):
        source = {"endOffset": read, "latestOffset": newest}
        self.name = name
        self.lastProgress = {"sources": [source], "batchDuration": 1500, "numInputRows": rows}


def values(collector, name):
    found = [family for family in collector.collect() if family.name == name]
    return {sample.labels["topic"]: sample.value for sample in found[0].samples}


def test_waiting_messages_are_the_gap_between_kafka_and_spark():
    collector = metrics.StreamMetrics()
    behind = Query(
        "sales_line", '{"sales_line": {"0": 5, "1": 7}}', '{"sales_line": {"0": 9, "1": 7}}'
    )
    new = Query("product_review", "null", '{"product_review": {"0": 3}}')
    empty = Query("price_change", None, "null", rows=0)
    stopped = Query("stopped", None, None)
    stopped.lastProgress = None
    collector.watch([behind, new, empty, stopped])
    waiting = values(collector, "finny_waiting_messages")
    assert waiting == {"sales_line": 4, "product_review": 3}  # Unknown is not zero.
    assert values(collector, "finny_batch_seconds") == {"sales_line": 1.5, "product_review": 1.5}


def test_the_last_message_is_known_before_a_new_one_arrives(loaded):
    collector = metrics.StreamMetrics()
    collector.start(loaded["sales_line"], {}, {}, newest=1000.0)
    collector.start(loaded["price_change"], {}, {})  # Nothing has ever arrived.
    assert values(collector, "finny_last_message_timestamp_seconds") == {"sales_line": 1000.0}


def test_every_unreadable_message_counts_as_one_reason():
    assert metrics.short_reason("unreadable: schema 7 is unknown") == "unreadable"
    assert metrics.short_reason("quantity: is missing") == "quantity: is missing"
