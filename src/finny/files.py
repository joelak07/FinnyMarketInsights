"""Load files from the landing folder into the lake, with the same checks as live data.

A file is loaded when it is new or its contents have changed. Loading a file replaces every
row that came from it before, so loading it twice gives the same result.

Many files are loaded in parts, so memory use doesn't grow with the length of the history.
"""

from __future__ import annotations

import csv
import hashlib
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

import pyarrow.parquet as pq
from delta.tables import DeltaTable
from pyspark.sql import DataFrame, SparkSession
from pyspark.sql import functions as F
from pyspark.sql.types import StructType
from pyspark.sql.window import Window

from finny.contracts import Contract
from finny.lake import LAKE, Tables, file_loads

# With 1 GB of memory for Spark, loading all 6.6 million sales at once can run out.
ROWS_AT_ONCE = 500_000

_LOADS = "source STRING, source_file STRING, rows BIGINT, md5 STRING, loaded_at TIMESTAMP"


@dataclass(frozen=True)
class Landed:
    source: str
    name: str  # Path in the landing folder, such as sales_line/date=2026-08-12/part-0.parquet.
    rows: int
    md5: str

    @property
    def day(self) -> date | None:
        folder = self.name.split("/")[1]
        return date.fromisoformat(folder[5:]) if folder.startswith("date=") else None


def _inspect(landing: Path, path: Path) -> Landed:
    if path.suffix == ".parquet":
        rows = pq.read_metadata(path).num_rows
    else:
        with path.open(encoding="utf-8", newline="") as file:
            rows = sum(1 for _ in csv.reader(file)) - 1
    name = path.relative_to(landing).as_posix()
    return Landed(name.split("/")[0], name, rows, hashlib.md5(path.read_bytes()).hexdigest())


def landed(landing: Path, source: str) -> list[Landed]:
    paths = sorted(p for p in (landing / source).rglob("*") if p.suffix in (".parquet", ".csv"))
    with ThreadPoolExecutor(8) as pool:
        return list(pool.map(lambda path: _inspect(landing, path), paths))


def parts(files: list[Landed], limit: int) -> Iterator[list[Landed]]:
    """Split the files, in order, into parts of at most `limit` rows, or one bigger file."""
    part, rows = [], 0
    for file in files:
        if part and rows + file.rows > limit:
            yield part
            part, rows = [], 0
        part.append(file)
        rows += file.rows
    if part:
        yield part


def load(
    spark: SparkSession,
    loaded: dict[str, Contract],
    landing: Path,
    root: Path = LAKE,
    start: date | None = None,
    end: date | None = None,
) -> dict[str, int]:
    """Load new and changed files, and reload every file dated from start to end, inclusive."""
    spark.sql(f"CREATE TABLE IF NOT EXISTS delta.`{file_loads(root)}` ({_LOADS}) USING delta")
    known = {
        row.source_file: row.md5
        for row in spark.read.format("delta").load(file_loads(root)).collect()
    }
    counts = {}
    for contract in loaded.values():
        tables = Tables(contract, root)
        tables.create(spark)
        todo = [
            file
            for file in landed(landing, contract.name)
            if known.get(file.name) != file.md5
            or (start and end and file.day and start <= file.day <= end)
        ]
        for part in parts(todo, ROWS_AT_ONCE):
            _load(spark, tables, landing, part)
            _remember(spark, root, part)
        counts[contract.name] = len(todo)
        print(f"{contract.name}: {len(todo)} files, {sum(f.rows for f in todo):,} rows", flush=True)
    return counts


def _read(spark: SparkSession, contract: Contract, landing: Path, files: list[Landed]) -> DataFrame:
    """Each row as `record`, the original as `value`, and the file it came from."""
    paths = [str(landing / file.name) for file in files]
    schema = StructType.fromDDL(contract.spark_columns)
    names = schema.fieldNames()
    if files[0].name.endswith(".parquet"):
        frame = spark.read.schema(schema).parquet(*paths)
        frame = frame.withColumn("bad_line", F.lit(None).cast("string"))
    else:
        frame = (
            spark.read.schema(schema.add("bad_line", "string"))
            .option("header", "true")
            .option("enforceSchema", "false")  # Fail if the column names don't match.
            .option("columnNameOfCorruptRecord", "bad_line")
            .csv(paths)
        )
    location = F.expr("url_decode(_metadata.file_path)")
    return frame.select(
        F.struct(*names).alias("record"),
        F.coalesce("bad_line", F.to_json(F.struct(*names))).cast("binary").alias("value"),
        F.regexp_extract(location, f"({contract.name}/.*)$", 1).alias("source_file"),
    )


def _load(spark: SparkSession, tables: Tables, landing: Path, files: list[Landed]) -> None:
    contract = tables.contract
    key = contract.key
    rows = _read(spark, contract, landing, files).withColumn(
        "reasons", F.expr(contract.spark_violations("record"))
    )
    rows.persist()  # Three tables are written from these rows, so read the files only once.
    quarantine = rows.where(F.size("reasons") > 0).select("value", "reasons", "source_file")

    passed = rows.where(F.size("reasons") == 0).select("record.*", "source_file")
    match = list(key)
    if contract.is_topic:
        passed = passed.withColumn("event_date", F.to_date("event_time"))
        match.append("event_date")
    # A row is a repeat if its key came earlier in these files, or came from anywhere else.
    names = ", ".join(f"'{file.name}'" for file in files)
    others = tables.read(spark, "clean").where(
        f"source_file IS NULL OR source_file NOT IN ({names})"
    )
    if contract.is_topic:
        # The clean table is split by day, so open only the days these files hold.
        days = passed.agg(F.min("event_date"), F.max("event_date")).first()
        if days[0]:
            others = others.where(F.col("event_date").between(*days))
    others = others.select(*match, F.lit(True).alias("known"))
    first = Window.partitionBy(*key).orderBy("source_file")
    marked = passed.withColumn("n", F.row_number().over(first)).join(others, match, "left")
    is_repeat = (F.col("n") > 1) | F.col("known").isNotNull()
    clean = marked.where(~is_repeat).drop("n", "known")
    duplicates = marked.where(is_repeat).select(*match, "source_file")
    if contract.is_topic:
        # One file per day, so reading one day never opens the others.
        clean = clean.repartition(16, "event_date")

    for layer, frame in (("duplicates", duplicates), ("quarantine", quarantine), ("clean", clean)):
        if layer != "clean":
            # These tables are split by the day Kafka received the row, which a file row lacks.
            frame = frame.withColumn("kafka_date", F.lit(None).cast("date"))
        (
            frame.write.format("delta")
            .mode("overwrite")
            .option("replaceWhere", f"source_file IN ({names})")
            .save(tables.path(layer))
        )
    rows.unpersist()


def _remember(spark: SparkSession, root: Path, files: list[Landed]) -> None:
    """Record the files last. If loading crashed before this, they are simply loaded again."""
    now = datetime.now(UTC)
    new = spark.createDataFrame([(f.source, f.name, f.rows, f.md5, now) for f in files], _LOADS)
    (
        DeltaTable.forPath(spark, file_loads(root))
        .alias("old")
        .merge(new.alias("new"), "old.source_file = new.source_file")
        .whenMatchedUpdateAll()
        .whenNotMatchedInsertAll()
        .execute()
    )
