"""Read Kafka into the lake: raw, then clean, duplicates and quarantine.

Spark can run a batch again after a crash, with exactly the same messages. Every write
here is safe to repeat:

- Appends carry the query's ID and the batch number, and Delta Lake skips a pair it has seen.
- Clean is a MERGE that only inserts keys that are not there yet.
- A duplicate is a message whose key in clean came from a different Kafka position. That
  gives the same answer however many times the batch runs.
"""

from __future__ import annotations

import json
import os
from collections import Counter
from collections.abc import Callable
from functools import partial

from delta.tables import DeltaTable
from pyspark.sql import DataFrame, SparkSession
from pyspark.sql import functions as F
from pyspark.sql.avro.functions import from_avro
from pyspark.sql.window import Window

from finny import kafka
from finny.contracts import Contract
from finny.lake import Tables, finished_totals
from finny.metrics import StreamMetrics, short_reason

MAX_MESSAGES_PER_BATCH = 20_000
TRIGGER = "15 seconds"

SOURCE_COLUMNS = ["kafka_partition", "kafka_offset", "kafka_time", "kafka_date", "batch_id"]

# Given a schema ID, returns the schema, or an empty string and why it can't be used.
Lookup = Callable[[int], tuple[str, str]]


def check(raw: DataFrame, contract: Contract, lookup: Lookup) -> DataFrame:
    """Decode each message and add `record`, `schema_id` and `reasons`.

    The Confluent format is a zero byte, a 4-byte schema ID, then Avro. from_avro can't read
    that header, so it is removed here and each message is decoded with its own schema.
    """
    has_header = "length(value) > 5 AND substring(value, 1, 1) = X'00'"
    schema_id = "CAST(conv(hex(substring(value, 2, 4)), 16, 10) AS BIGINT)"
    messages = raw.withColumn("schema_id", F.expr(f"CASE WHEN {has_header} THEN {schema_id} END"))
    payload = F.expr("substring(value, 6)")

    # Reading with the contract's schema gives every version of a message the same columns.
    options = {"mode": "PERMISSIVE", "avroSchema": contract.avro_json}
    record = F.lit(None).cast(_record_type(raw.sparkSession, contract))
    unusable = F.when(F.col("schema_id").isNull(), "unreadable: not in the registry's Avro format")
    ids = [row.schema_id for row in messages.select("schema_id").distinct().collect()]
    for found in sorted(i for i in ids if i is not None):
        schema, reason = lookup(found)
        match = F.col("schema_id") == found
        if schema:
            decoded = from_avro(payload, schema, options)
            record = F.when(match, decoded).otherwise(record)
        else:
            unusable = unusable.when(match, reason)

    # For bytes it can't decode, from_avro returns a record whose fields are all null.
    unreadable = F.col(f"record.{contract.key[0]}").isNull()
    return (
        messages.withColumn("record", record)
        .withColumn("unusable", unusable)
        .withColumn(
            "reasons",
            F.when(F.col("unusable").isNotNull(), F.array("unusable"))
            .when(unreadable, F.array(F.lit("unreadable: does not match its schema")))
            .otherwise(F.expr(contract.spark_violations("record"))),
        )
        .drop("unusable")
    )


def _record_type(spark: SparkSession, contract: Contract):
    empty = spark.createDataFrame([], "value BINARY")
    return empty.select(from_avro("value", contract.avro_json).alias("r")).schema["r"].dataType


def process(
    batch: DataFrame,
    batch_id: int,
    tables: Tables,
    query_id: str,
    lookup: Lookup,
    after: Callable[[str], None] = lambda step: None,
    metrics: StreamMetrics | None = None,
) -> None:
    """Write one batch. `after` is called when each table is written, so tests can crash there."""
    contract = tables.contract
    spark = batch.sparkSession

    def append(frame: DataFrame, layer: str) -> None:
        (
            frame.write.format("delta")
            .mode("append")
            .option("txnAppId", query_id)
            .option("txnVersion", batch_id)
            .save(tables.path(layer))
        )
        after(layer)

    raw = batch.select(
        F.col("partition").alias("kafka_partition"),
        F.col("offset").alias("kafka_offset"),
        F.col("timestamp").alias("kafka_time"),
        F.to_date("timestamp").alias("kafka_date"),
        F.lit(batch_id).cast("long").alias("batch_id"),
        "key",
        "value",
    ).persist()
    checked = None
    try:
        append(raw, "raw")
        checked = check(raw, contract, lookup).persist()
        passed = (
            checked.where(F.size("reasons") == 0)
            .select("record.*", *SOURCE_COLUMNS)
            .withColumn("event_date", F.to_date("event_time"))
        )
        dates = [row.event_date for row in passed.select("event_date").distinct().collect()]
        if dates:
            _merge(spark, tables, passed, dates)
        after("clean")
        if dates:
            append(_duplicates(spark, tables, passed, dates), "duplicates")
        failed = checked.where(F.size("reasons") > 0)
        append(failed.select(*SOURCE_COLUMNS, "key", "value", "schema_id", "reasons"), "quarantine")
        if metrics:
            _measure(metrics, spark, tables, batch_id, raw, failed, dates)
    finally:
        raw.unpersist()
        if checked is not None:
            checked.unpersist()


def _measure(
    metrics: StreamMetrics,
    spark: SparkSession,
    tables: Tables,
    batch_id: int,
    raw: DataFrame,
    failed: DataFrame,
    dates: list,
) -> None:
    """Report the batch. Clean and duplicates are counted in the tables, not worked out."""
    mine = F.col("batch_id") == batch_id
    seen = raw.agg(
        F.count("*").alias("rows"),
        F.min("kafka_time").cast("double").alias("oldest"),
        F.max("kafka_time").cast("double").alias("newest"),
    ).first()
    if not seen["rows"]:
        return  # The first batch of a new topic can be empty.
    reasons = _by_reason(failed)
    clean = tables.read(spark, "clean").where(F.col("event_date").isin(dates) & mine)
    records = {
        "raw": seen["rows"],
        "clean": clean.count() if dates else 0,
        "duplicates": tables.read(spark, "duplicates").where(mine).count(),
        "quarantine": sum(reasons.values()),
    }
    metrics.batch(tables.contract.name, records, reasons, seen["oldest"], seen["newest"])


def _by_reason(failed: DataFrame) -> dict[str, int]:
    """Broken records by their first reason."""
    counts: Counter[str] = Counter()
    for row in failed.groupBy(F.col("reasons")[0].alias("reason")).count().collect():
        counts[short_reason(row["reason"])] += row["count"]
    return dict(counts)


def _merge(spark: SparkSession, tables: Tables, passed: DataFrame, dates: list) -> None:
    key = tables.contract.key
    first = Window.partitionBy(*key).orderBy("kafka_partition", "kafka_offset")
    unique = passed.withColumn("n", F.row_number().over(first)).where("n = 1").drop("n")
    # Naming the dates lets Delta Lake skip the files of every other day.
    days = ", ".join(f"DATE'{day}'" for day in sorted(dates))
    same = " AND ".join(f"old.{name} = new.{name}" for name in [*key, "event_date"])
    (
        DeltaTable.forPath(spark, tables.path("clean"))
        .alias("old")
        .merge(unique.alias("new"), f"old.event_date IN ({days}) AND {same}")
        .withSchemaEvolution()  # A newer contract may add an optional field.
        .whenNotMatchedInsertAll()
        .execute()
    )


def _duplicates(spark: SparkSession, tables: Tables, passed: DataFrame, dates: list) -> DataFrame:
    match = [*tables.contract.key, "event_date"]
    kept = (
        tables.read(spark, "clean")
        .where(F.col("event_date").isin(dates))
        .select(
            *match,
            F.col("kafka_partition").alias("kept_partition"),
            F.col("kafka_offset").alias("kept_offset"),
        )
    )
    # A row loaded from a history file has no Kafka position, so compare null-safely.
    is_kept = F.col("kafka_partition").eqNullSafe(F.col("kept_partition")) & F.col(
        "kafka_offset"
    ).eqNullSafe(F.col("kept_offset"))
    return passed.join(kept, match).where(~is_kept).select(*match, *SOURCE_COLUMNS)


def _query_id(tables: Tables) -> str:
    """Spark's ID for this query. It lasts as long as the checkpoint.

    Batch numbers restart at 0 with a new checkpoint. A fixed name would then make Delta Lake
    skip new data as if it had seen it before.
    """
    return json.loads((tables.checkpoint / "metadata").read_text(encoding="utf-8"))["id"]


def _write_batch(
    batch: DataFrame,
    batch_id: int,
    tables: Tables,
    lookup: Lookup,
    after: Callable[[str], None],
    metrics: StreamMetrics | None,
) -> None:
    process(batch, batch_id, tables, _query_id(tables), lookup, after, metrics)
    print(f"{tables.contract.name}: batch {batch_id} written", flush=True)


def _crash(at: str, step: str) -> None:
    if step == at:
        print(f"Crashing on purpose after writing {step}.", flush=True)
        os._exit(1)


def run(
    spark: SparkSession,
    loaded: dict[str, Contract],
    once: bool = False,
    crash_after: str | None = None,
) -> None:
    """Run one query per topic, so a problem in one topic's data can be traced to it."""
    client = kafka.registry()
    metrics = None if once else StreamMetrics()
    queries = []
    for contract in loaded.values():
        if not contract.is_topic:
            continue
        tables = Tables(contract)
        tables.create(spark)
        lookup = partial(kafka.writer_schema, client, name=contract.name)
        after = partial(_crash, crash_after)
        if metrics:
            records, broken, newest = finished_totals(spark, tables)
            metrics.start(contract, records, _by_reason(broken), newest)
        write = partial(_write_batch, tables=tables, lookup=lookup, after=after, metrics=metrics)
        messages = (
            spark.readStream.format("kafka")
            .option("kafka.bootstrap.servers", kafka.BOOTSTRAP)
            .option("subscribe", contract.name)
            .option("startingOffsets", "earliest")
            .option("maxOffsetsPerTrigger", MAX_MESSAGES_PER_BATCH)
            # If Kafka deleted messages before they were read, stop instead of hiding the gap.
            .option("failOnDataLoss", "true")
            .load()
        )
        trigger = {"availableNow": True} if once else {"processingTime": TRIGGER}
        queries.append(
            messages.writeStream.queryName(contract.name)
            .option("checkpointLocation", str(tables.checkpoint))
            .trigger(**trigger)
            .foreachBatch(write)
            .start()
        )
    if metrics:
        metrics.watch(queries)
        metrics.serve()
    try:
        if once:
            for query in queries:
                query.awaitTermination()
        else:
            # Returns when any query fails. The container then restarts and all continue.
            spark.streams.awaitAnyTermination()
    finally:
        for query in queries:
            query.stop()
