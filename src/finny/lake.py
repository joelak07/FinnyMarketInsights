"""The Delta Lake tables, and the check that they balance.

Each topic has four tables:

- raw: every message exactly as received
- clean: messages that passed the contract, one row per contract key
- duplicates: messages that passed but whose key was already in clean
- quarantine: messages that failed, with the reasons

So for every topic and day: raw = clean + duplicates + quarantine.

Files are loaded into the same tables, but they are not copied to raw. The landing folder
already holds them exactly as received. Each row keeps the name of its file, so the same
check works per file.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from delta.tables import DeltaTable
from pyspark.sql import DataFrame, SparkSession
from pyspark.sql import functions as F

from finny.contracts import Contract

LAYERS = ["raw", "clean", "duplicates", "quarantine"]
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
        keys = self.contract.spark_key_columns
        event = "event_date DATE, " if self.contract.is_topic else ""
        layers = {
            "raw": (f"{_SOURCE}, key BINARY, value BINARY", "kafka_date"),
            "clean": (
                f"{self.contract.spark_columns}, {event}{_SOURCE}",
                "event_date" if event else None,
            ),
            "duplicates": (f"{keys}, {event}{_SOURCE}", "kafka_date"),
            "quarantine": (
                f"{_SOURCE}, key BINARY, value BINARY, schema_id BIGINT, reasons ARRAY<STRING>",
                "kafka_date",
            ),
        }
        for layer, (columns, partition) in layers.items():
            if layer == "raw" and not self.contract.is_topic:
                continue
            table = f"delta.`{self.path(layer)}`"
            partitioned = f"PARTITIONED BY ({partition})" if partition else ""
            spark.sql(f"CREATE TABLE IF NOT EXISTS {table} ({columns}) USING delta {partitioned}")
            # Added separately, because tables from before files were loaded don't have it.
            if layer != "raw" and "source_file" not in self.read(spark, layer).columns:
                spark.sql(f"ALTER TABLE {table} ADD COLUMNS (source_file STRING)")

    def read(self, spark: SparkSession, layer: str) -> DataFrame:
        return spark.read.format("delta").load(self.path(layer))

    def last_batch(self) -> int:
        """The last batch Spark finished. Tables may already hold part of the next one."""
        commits = self.checkpoint / "commits"
        return max((int(p.name) for p in commits.glob("*") if p.name.isdigit()), default=-1)


def balance(spark: SparkSession, tables: Tables) -> tuple[list[dict], list[str]]:
    """Return the counts per day and a list of problems. Unfinished batches are left out."""
    last = tables.last_batch()
    frames = {layer: tables.read(spark, layer).where(F.col("batch_id") <= last) for layer in LAYERS}
    counts = None
    for layer, frame in frames.items():
        part = frame.select("kafka_date", F.lit(layer).alias("layer"))
        counts = part if counts is None else counts.unionAll(part)
    rows = counts.groupBy("kafka_date").pivot("layer", LAYERS).count().fillna(0)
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
    return days, problems


def finished_totals(spark: SparkSession, tables: Tables) -> tuple[dict, DataFrame, float | None]:
    """Records per table, the broken ones themselves, and when Kafka received the newest record.

    Only finished Kafka batches count.
    """
    last = tables.last_batch()
    frames = {layer: tables.read(spark, layer).where(F.col("batch_id") <= last) for layer in LAYERS}
    newest = frames["raw"].agg(F.max("kafka_time").cast("double")).first()[0]
    records = {layer: frame.count() for layer, frame in frames.items()}
    return records, frames["quarantine"], newest


def balance_files(spark: SparkSession, tables: Tables) -> tuple[dict, list[str]]:
    """The same check for loaded files. What was received is counted from the file itself."""
    loads = spark.read.format("delta").load(file_loads(tables.root))
    mine = loads.where(F.col("source") == tables.contract.name)
    received = {row.source_file: row["rows"] for row in mine.collect()}
    total = {"raw": sum(received.values())}
    stored = dict.fromkeys(received, 0)
    for layer in LAYERS[1:]:
        frame = tables.read(spark, layer).where("source_file IS NOT NULL")
        counts = dict(frame.groupBy("source_file").count().collect())
        total[layer] = sum(counts.values())
        for file, count in counts.items():
            stored[file] = stored.get(file, 0) + count
    problems = [
        f"{file}: {received.get(file, 0)} rows in the file, but the tables add up to {count}"
        for file, count in sorted(stored.items())
        if count != received.get(file, 0)
    ]
    return total, problems


def repeated_keys(spark: SparkSession, tables: Tables) -> list[str]:
    clean = tables.read(spark, "clean")
    repeated = clean.groupBy(*tables.contract.key).count().where("count > 1").count()
    if repeated:
        return [f"{tables.contract.name}: {repeated} keys are in clean more than once"]
    return []


def file_loads(root: Path = LAKE) -> str:
    """The path of the table that remembers which files were loaded."""
    return str(root / "file_loads")


def report(
    spark: SparkSession,
    loaded: dict[str, Contract],
    record: Callable[[list[tuple], list[str]], None] | None = None,
) -> int:
    """Print the counts and any problems. `record` can also keep them somewhere."""
    results = []
    print(
        f"{'source':<16}{'received on':<13}{'raw':>10}{'clean':>10}{'duplicate':>11}{'broken':>8}"
    )
    problems = []
    for contract in loaded.values():
        tables = Tables(contract)
        if not DeltaTable.isDeltaTable(spark, tables.path("quarantine")):
            # Nothing has been loaded for the lists until the first file load.
            if contract.is_topic:
                problems.append(f"{contract.name}: no tables yet. Run the stream or load files")
            continue
        lines = []
        if DeltaTable.isDeltaTable(spark, file_loads()):
            counts, found = balance_files(spark, tables)
            lines += [("files", counts)] if counts["raw"] else []
            problems += found
        if contract.is_topic:
            days, found = balance(spark, tables)
            lines += [(str(day["kafka_date"]), day) for day in days]
            problems += found
        problems += repeated_keys(spark, tables)
        for received, d in lines:
            results.append((contract.name, received, *(d[layer] for layer in LAYERS)))
            print(
                f"{contract.name:<16}{received:<13}{d['raw']:>10,}{d['clean']:>10,}"
                f"{d['duplicates']:>11,}{d['quarantine']:>8,}"
            )
    if record:
        record(results, problems)
    print("\n".join(problems) or "Balanced: nothing lost, nothing counted twice.")
    return 1 if problems else 0
