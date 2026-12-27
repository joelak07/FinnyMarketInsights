"""The Delta Lake tables, and the check that they balance.

Each topic has four tables:

- raw: every message exactly as received
- clean: messages that passed the contract, one row per contract key
- duplicates: messages that passed but whose key was already in clean
- quarantine: messages that failed, with the reasons

So for every topic and day: raw = clean + duplicates + quarantine.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from delta.tables import DeltaTable
from pyspark.sql import DataFrame, SparkSession
from pyspark.sql import functions as F

from finny.contracts import Contract

LAKE = Path(os.environ.get("FINNY_LAKE", "lake"))

# Where a message was in Kafka, and which Spark batch read it.
_SOURCE = (
    "kafka_partition INT, kafka_offset BIGINT, kafka_time TIMESTAMP, kafka_date DATE, "
    "batch_id BIGINT"
)


def session() -> SparkSession:
    settings = {
        "spark.sql.extensions": "io.delta.sql.DeltaSparkSessionExtension",
        "spark.sql.catalog.spark_catalog": "org.apache.spark.sql.delta.catalog.DeltaCatalog",
        "spark.sql.session.timeZone": "UTC",
        "spark.driver.memory": os.environ.get("FINNY_SPARK_MEMORY", "1536m"),
        # The volume is small, so more partitions would only make more tiny files.
        "spark.sql.shuffle.partitions": "2",
        # Delta Lake splits each table's metadata into 50 parts by default, for far bigger tables.
        "spark.databricks.delta.snapshotPartitions": "2",
        "spark.databricks.delta.autoCompact.enabled": "true",
        "spark.ui.showConsoleProgress": "false",
    }
    builder = SparkSession.builder.master("local[2]").appName("finny")
    for name, value in settings.items():
        builder = builder.config(name, value)
    spark = builder.getOrCreate()
    spark.sparkContext.setLogLevel("WARN")
    return spark


@dataclass(frozen=True)
class Tables:
    """The paths of one topic's tables. The checkpoint is with them, so they are reset together."""

    contract: Contract
    root: Path = LAKE

    def path(self, layer: str) -> str:
        return str(self.root / layer / self.contract.name)

    @property
    def checkpoint(self) -> Path:
        return self.root / "checkpoints" / self.contract.name

    def create(self, spark: SparkSession) -> None:
        keys = ", ".join(f"{name} STRING" for name in self.contract.key)
        layers = {
            "raw": (f"{_SOURCE}, key BINARY, value BINARY", "kafka_date"),
            "clean": (f"{self.contract.spark_columns}, event_date DATE, {_SOURCE}", "event_date"),
            "duplicates": (f"{keys}, event_date DATE, {_SOURCE}", "kafka_date"),
            "quarantine": (
                f"{_SOURCE}, key BINARY, value BINARY, schema_id BIGINT, reasons ARRAY<STRING>",
                "kafka_date",
            ),
        }
        for layer, (columns, partition) in layers.items():
            spark.sql(
                f"CREATE TABLE IF NOT EXISTS delta.`{self.path(layer)}` ({columns}) "
                f"USING delta PARTITIONED BY ({partition})"
            )

    def read(self, spark: SparkSession, layer: str) -> DataFrame:
        return spark.read.format("delta").load(self.path(layer))

    def last_batch(self) -> int:
        """The last batch Spark finished. Tables may already hold part of the next one."""
        commits = self.checkpoint / "commits"
        return max((int(p.name) for p in commits.glob("*") if p.name.isdigit()), default=-1)


def balance(spark: SparkSession, tables: Tables) -> tuple[list[dict], list[str]]:
    """Return the counts per day and a list of problems. Unfinished batches are left out."""
    last = tables.last_batch()
    layers = ["raw", "clean", "duplicates", "quarantine"]
    frames = {layer: tables.read(spark, layer).where(F.col("batch_id") <= last) for layer in layers}
    counts = None
    for layer, frame in frames.items():
        part = frame.select("kafka_date", F.lit(layer).alias("layer"))
        counts = part if counts is None else counts.unionAll(part)
    rows = counts.groupBy("kafka_date").pivot("layer", layers).count().fillna(0)
    days = [row.asDict() for row in rows.orderBy("kafka_date").collect()]

    name = tables.contract.name
    problems = [
        f"{name} {d['kafka_date']}: {d['raw']} raw, but the other tables add up to "
        f"{d['clean'] + d['duplicates'] + d['quarantine']}"
        for d in days
        if d["raw"] != d["clean"] + d["duplicates"] + d["quarantine"]
    ]
    # Kafka numbers messages without gaps, so a gap or a repeat in raw is an error.
    offsets = (
        frames["raw"]
        .groupBy("kafka_partition")
        .agg(
            F.count("*").alias("rows"),
            F.countDistinct("kafka_offset").alias("unique"),
            (F.max("kafka_offset") - F.min("kafka_offset") + 1).alias("expected"),
        )
    )
    for row in offsets.collect():
        where = f"{name} partition {row.kafka_partition}"
        if row.unique < row.expected:
            problems.append(f"{where}: {row.expected - row.unique} messages are missing from raw")
        if row.rows > row.unique:
            problems.append(f"{where}: {row.rows - row.unique} messages are in raw twice")
    repeated = frames["clean"].groupBy(*tables.contract.key).count().where("count > 1").count()
    if repeated:
        problems.append(f"{name}: {repeated} keys are in clean more than once")
    return days, problems


def report(spark: SparkSession, loaded: dict[str, Contract]) -> int:
    print(f"{'topic':<16}{'received on':<13}{'raw':>9}{'clean':>9}{'duplicate':>11}{'broken':>8}")
    problems = []
    for contract in loaded.values():
        tables = Tables(contract)
        if not contract.is_topic:
            continue
        if not DeltaTable.isDeltaTable(spark, tables.path("quarantine")):
            problems.append(f"{contract.name}: no tables yet. Start the stream first")
            continue
        days, found = balance(spark, tables)
        problems += found
        for d in days:
            print(
                f"{contract.name:<16}{d['kafka_date']!s:<13}{d['raw']:>9,}{d['clean']:>9,}"
                f"{d['duplicates']:>11,}{d['quarantine']:>8,}"
            )
    print("\n".join(problems) or "Balanced: nothing lost, nothing counted twice.")
    return 1 if problems else 0
