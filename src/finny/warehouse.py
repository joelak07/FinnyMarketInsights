"""Copy clean records from the lake to Postgres, one whole day at a time.

A day is copied when its contents differ from the copy in Postgres. This is how a sale that
arrives three days late causes only its own day to be rebuilt.
"""

from __future__ import annotations

import os
from datetime import date

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict
from pyspark.sql import DataFrame, SparkSession
from pyspark.sql import functions as F

from finny.contracts import Contract
from finny.lake import Tables

POSTGRES = os.environ.get("FINNY_POSTGRES", "postgresql://finny:finny@127.0.0.1:5433/finny")

_SETUP = """
CREATE SCHEMA IF NOT EXISTS lake;
CREATE SCHEMA IF NOT EXISTS incoming;
CREATE SEQUENCE IF NOT EXISTS lake.load_id;
CREATE TABLE IF NOT EXISTS lake.day_load (
    source text, event_date date, rows bigint, fingerprint bigint,
    from_file boolean, load_id bigint, loaded_at timestamptz DEFAULT now(),
    PRIMARY KEY (source, event_date)
);
"""


_CHECKS = """
CREATE SCHEMA IF NOT EXISTS ops;
CREATE TABLE IF NOT EXISTS ops.balance_check (
    checked_at timestamptz, passed boolean, problems text[]
);
CREATE TABLE IF NOT EXISTS ops.balance_count (
    checked_at timestamptz, source text, received text,
    raw bigint, clean bigint, duplicates bigint, quarantine bigint
);
"""


def record_check(results: list[tuple], problems: list[str]) -> None:
    """Keep the outcome of a balance check for the health dashboard."""
    with psycopg.connect(POSTGRES) as db:
        db.execute(_CHECKS)
        now = db.execute("SELECT now()").fetchone()[0]
        db.execute(
            "INSERT INTO ops.balance_check VALUES (%s, %s, %s)", [now, not problems, problems]
        )
        with db.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO ops.balance_count VALUES (%s, %s, %s, %s, %s, %s, %s)",
                [(now, *result) for result in results],
            )


def publish(
    spark: SparkSession,
    loaded: dict[str, Contract],
    start: date | None = None,
    end: date | None = None,
) -> None:
    """Copy every changed day, and every day from start to end, inclusive."""
    with psycopg.connect(POSTGRES) as db:
        db.execute(_SETUP)
        load_id = db.execute("SELECT nextval('lake.load_id')").fetchone()[0]
        for contract in loaded.values():
            _create(db, contract)
        db.commit()
        for contract in loaded.values():
            clean = Tables(contract).read(spark, "clean")
            if contract.is_topic:
                _publish_days(db, clean, contract, load_id, start, end)
            else:
                _publish_all(db, clean, contract)


def _create(db: psycopg.Connection, contract: Contract) -> None:
    columns = dict(contract.postgres_columns)
    if contract.is_topic:
        columns["event_date"] = "date"
    name = sql.Identifier(contract.name)
    db.execute(sql.SQL("CREATE TABLE IF NOT EXISTS lake.{} ()").format(name))
    for column, kind in columns.items():
        # Column by column, so an optional field added to a contract later also appears.
        db.execute(
            sql.SQL("ALTER TABLE lake.{} ADD COLUMN IF NOT EXISTS {} {}").format(
                name, sql.Identifier(column), sql.SQL(kind)
            )
        )
    if contract.is_topic:
        index = sql.Identifier(f"{contract.name}_event_date")
        db.execute(
            sql.SQL("CREATE INDEX IF NOT EXISTS {} ON lake.{} (event_date)").format(index, name)
        )


def _publish_days(
    db: psycopg.Connection,
    clean: DataFrame,
    contract: Contract,
    load_id: int,
    start: date | None,
    end: date | None,
) -> None:
    fields = list(contract.postgres_columns)
    found = (
        clean.groupBy("event_date")
        .agg(
            F.count("*").alias("lines"),
            F.expr(f"bit_xor(xxhash64({', '.join(fields)}))").alias("fingerprint"),
            F.expr("bool_and(source_file IS NOT NULL)").alias("from_file"),
        )
        .collect()
    )
    query = "SELECT event_date, rows, fingerprint FROM lake.day_load WHERE source = %s"
    copied = {day: (rows, mark) for day, rows, mark in db.execute(query, [contract.name])}
    changed = [
        row
        for row in found
        if copied.get(row.event_date) != (row.lines, row.fingerprint)
        or (start and end and start <= row.event_date <= end)
    ]
    removed = copied.keys() - {row.event_date for row in found}
    days = sorted({row.event_date for row in changed} | removed)
    if days:
        columns = [*fields, "event_date"]
        rows = clean.where(F.col("event_date").isin(days)) if len(days) < len(found) else clean
        _send(db, rows.select(columns), contract, columns)
        # One transaction: a reader sees the old days or the new ones, never a mixture.
        with db.transaction():
            db.execute(
                sql.SQL("DELETE FROM lake.{} WHERE event_date = ANY(%s)").format(
                    sql.Identifier(contract.name)
                ),
                [days],
            )
            _receive(db, contract, columns)
            db.execute(
                "DELETE FROM lake.day_load WHERE source = %s AND event_date = ANY(%s)",
                [contract.name, days],
            )
            with db.cursor() as cursor:
                cursor.executemany(
                    "INSERT INTO lake.day_load VALUES (%s, %s, %s, %s, %s, %s)",
                    [
                        (contract.name, r.event_date, r.lines, r.fingerprint, r.from_file, load_id)
                        for r in changed
                    ],
                )
        db.commit()
    shown = f" ({', '.join(map(str, days))})" if 0 < len(days) <= 10 else ""
    print(f"{contract.name}: {len(days)} days copied{shown}", flush=True)


def _publish_all(db: psycopg.Connection, clean: DataFrame, contract: Contract) -> None:
    columns = list(contract.postgres_columns)
    _send(db, clean.select(columns), contract, columns)
    with db.transaction():
        db.execute(sql.SQL("DELETE FROM lake.{}").format(sql.Identifier(contract.name)))
        _receive(db, contract, columns)
    db.commit()
    print(f"{contract.name}: copied", flush=True)


def _send(db: psycopg.Connection, rows: DataFrame, contract: Contract, columns: list[str]) -> None:
    """Spark writes to a waiting table, because its parallel writers can't share a transaction."""
    name = sql.Identifier(contract.name)
    db.execute(sql.SQL("DROP TABLE IF EXISTS incoming.{}").format(name))
    db.execute(
        sql.SQL("CREATE UNLOGGED TABLE incoming.{} AS SELECT {} FROM lake.{} WITH NO DATA").format(
            name, _names(columns), name
        )
    )
    db.commit()
    server = conninfo_to_dict(POSTGRES)
    address = f"{server['host']}:{server.get('port', 5432)}/{server['dbname']}"
    (
        rows.write.format("jdbc")
        .mode("append")
        .option("url", f"jdbc:postgresql://{address}?reWriteBatchedInserts=true")
        .option("driver", "org.postgresql.Driver")
        .option("user", server["user"])
        .option("password", server["password"])
        .option("dbtable", f"incoming.{contract.name}")
        .option("batchsize", 10_000)
        .option("numPartitions", 2)
        .save()
    )


def _receive(db: psycopg.Connection, contract: Contract, columns: list[str]) -> None:
    name = sql.Identifier(contract.name)
    db.execute(
        sql.SQL("INSERT INTO lake.{} ({}) SELECT {} FROM incoming.{}").format(
            name, _names(columns), _names(columns), name
        )
    )
    db.execute(sql.SQL("DROP TABLE incoming.{}").format(name))


def _names(columns: list[str]) -> sql.Composed:
    return sql.SQL(", ").join(map(sql.Identifier, columns))
