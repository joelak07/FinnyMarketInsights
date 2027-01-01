"""What the Spark stream reports to Prometheus: http://127.0.0.1:8000/metrics

The totals start from the lake's own tables, so a restart doesn't set them back to zero. Only
finished batches count, because Spark repeats an unfinished one.
"""

from __future__ import annotations

import json
import time
from collections import Counter
from collections.abc import Iterable, Iterator
from threading import Lock

from prometheus_client import start_http_server
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily, Metric
from prometheus_client.registry import REGISTRY, Collector

from finny.contracts import Contract

PORT = 8000


def short_reason(reason: str) -> str:
    """Every unreadable message counts as one reason. Some texts hold a random schema ID."""
    return "unreadable" if reason.startswith("unreadable") else reason


class StreamMetrics(Collector):
    def __init__(self) -> None:
        self._lock = Lock()
        self._records: Counter[tuple[str, str]] = Counter()
        self._reasons: Counter[tuple[str, str]] = Counter()
        self._allowed: dict[str, float] = {}
        self._delay: dict[str, float] = {}
        self._written: dict[str, float] = {}
        self._received: dict[str, float] = {}
        self._queries: list = []

    def start(
        self,
        contract: Contract,
        records: dict[str, int],
        reasons: dict[str, int],
        newest: float | None = None,
    ) -> None:
        """Set where a topic's totals begin. `newest` is when its last message was received."""
        with self._lock:
            self._allowed[contract.name] = contract.latency_seconds
            if newest is not None:
                self._received[contract.name] = newest
            for layer, count in records.items():
                self._records[contract.name, layer] = count
            # Known reasons start at zero, so the first broken record shows as a rise.
            for reason in {"unreadable", *contract.reasons} | reasons.keys():
                self._reasons[contract.name, reason] = reasons.get(reason, 0)

    def batch(
        self,
        topic: str,
        records: dict[str, int],
        reasons: dict[str, int],
        oldest: float,
        newest: float,
    ) -> None:
        """Add a finished batch. `oldest` and `newest` are when Kafka received its messages."""
        now = time.time()
        with self._lock:
            for layer, count in records.items():
                self._records[topic, layer] += count
            for reason, count in reasons.items():
                self._reasons[topic, reason] += count
            self._delay[topic] = now - oldest
            self._written[topic] = now
            self._received[topic] = max(newest, self._received.get(topic, 0))

    def watch(self, queries: Iterable) -> None:
        self._queries = list(queries)

    def serve(self) -> None:
        REGISTRY.register(self)
        start_http_server(PORT)

    def describe(self) -> list[Metric]:
        """Without this, registering would collect everything once before the stream runs."""
        return []

    def collect(self) -> Iterator[Metric]:
        with self._lock:
            records, reasons = dict(self._records), dict(self._reasons)
            by_topic = {
                "allowed_delay_seconds": ("The delay the data contract allows", self._allowed),
                "delay_seconds": (
                    "Time from Kafka to the clean table, for the oldest message in the last batch",
                    self._delay,
                ),
                "last_batch_timestamp_seconds": ("When the last batch was written", self._written),
                "last_message_timestamp_seconds": (
                    "When Kafka received the newest message that was written",
                    self._received,
                ),
            }
            gauges = {name: (text, dict(values)) for name, (text, values) in by_topic.items()}

        family = CounterMetricFamily(
            "finny_records", "Records per table", labels=["topic", "layer"]
        )
        for labels, count in records.items():
            family.add_metric(labels, count)
        yield family
        family = CounterMetricFamily(
            "finny_broken_records", "Records in quarantine by reason", labels=["topic", "reason"]
        )
        for labels, count in reasons.items():
            family.add_metric(labels, count)
        yield family

        progress = {q.name: q.lastProgress for q in self._queries}
        gauges["waiting_messages"] = (
            "Messages in Kafka that Spark has not read yet",
            {
                name: waiting
                for name, p in progress.items()
                if p and p["sources"] and (waiting := _waiting(p["sources"][0])) is not None
            },
        )
        gauges["batch_seconds"] = (
            "How long the last batch took",
            # Spark also reports the rounds in which it found nothing to do.
            {n: p["batchDuration"] / 1000 for n, p in progress.items() if p and p["numInputRows"]},
        )
        for name, (text, values) in gauges.items():
            family = GaugeMetricFamily(f"finny_{name}", text, labels=["topic"])
            for topic, value in values.items():
                family.add_metric([topic], value)
            yield family


def _waiting(source) -> int | None:
    """Kafka's newest position minus Spark's, added up over the partitions.

    When Spark repeats a batch after a restart, it hasn't asked Kafka for the newest position
    yet. That is unknown, not zero.
    """
    read, newest = _offsets(source["endOffset"]), _offsets(source["latestOffset"])
    if not newest:
        return None
    return sum(max(offset - read.get(where, 0), 0) for where, offset in newest.items())


def _offsets(text) -> dict[tuple[str, str], int]:
    """Before the first message, Spark gives the text "null"."""
    found = (json.loads(text) if isinstance(text, str) else text) or {}
    return {(topic, p): n for topic, parts in found.items() for p, n in parts.items()}
