"""Spark tests for loading files: docker compose run --rm spark-test -m spark"""

import shutil
from datetime import date, timedelta

import pyarrow as pa
import pyarrow.csv as pa_csv
import pyarrow.parquet as pq
import pytest

pytest.importorskip("pyspark")

from test_stream import encode, kafka_batch, lookup_for, spark  # noqa: E402, F401

from finny import files, lake, stream  # noqa: E402

pytestmark = pytest.mark.spark

DAY = date(2026, 8, 12)


@pytest.fixture
def landing(tmp_path, market):
    """Two small days of sales. The second day holds five lines twice."""
    folder = tmp_path / "landing"
    for day, repeats in ((DAY - timedelta(1), 0), (DAY, 5)):
        sales = market.day(day).sales.slice(0, 50)
        write_sales(folder, day, pa.concat_tables([sales, sales.slice(0, repeats)]))
    return folder


def write_sales(folder, day, table):
    path = folder / "sales_line" / f"date={day}" / "part-0.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(table, path)


def totals(spark, tables):  # noqa: F811
    counts, problems = lake.balance_files(spark, tables)
    assert problems + lake.repeated_keys(spark, tables) == []
    return tuple(counts[layer] for layer in lake.LAYERS)


def test_files_load_once_and_a_changed_file_replaces_its_rows(spark, loaded, landing, market):  # noqa: F811
    contract = {"sales_line": loaded["sales_line"]}
    root = landing.parent / "lake"
    tables = lake.Tables(loaded["sales_line"], root)
    assert files.load(spark, contract, landing, root) == {"sales_line": 2}
    assert totals(spark, tables) == (105, 100, 5, 0)
    assert files.load(spark, contract, landing, root) == {"sales_line": 0}
    assert files.load(spark, contract, landing, root, DAY, DAY) == {"sales_line": 1}
    assert totals(spark, tables) == (105, 100, 5, 0)

    write_sales(landing, DAY, market.day(DAY).sales.slice(0, 30))
    assert files.load(spark, contract, landing, root) == {"sales_line": 1}
    assert totals(spark, tables) == (80, 80, 0, 0)


def test_loading_in_parts_still_finds_repeats(spark, loaded, landing, market, monkeypatch):  # noqa: F811
    monkeypatch.setattr(files, "ROWS_AT_ONCE", 60)
    table = market.day(DAY).sales.slice(40, 20)
    pq.write_table(table, landing / "sales_line" / f"date={DAY}" / "part-1.parquet")
    root = landing.parent / "lake"
    tables = lake.Tables(loaded["sales_line"], root)
    contract = {"sales_line": loaded["sales_line"]}
    assert files.load(spark, contract, landing, root) == {"sales_line": 3}
    # Ten sales are in both files of the second day, which are loaded one after the other.
    assert totals(spark, tables) == (125, 110, 15, 0)
    assert files.load(spark, contract, landing, root, DAY, DAY) == {"sales_line": 2}
    assert totals(spark, tables) == (125, 110, 15, 0)


def test_files_are_split_by_rows():
    landed = [files.Landed("s", f"s/{n}", rows, "") for n, rows in enumerate([5, 5, 20, 1, 9, 1])]
    split = [[file.rows for file in part] for part in files.parts(landed, 10)]
    assert split == [[5, 5], [20], [1, 9], [1]]


def test_a_sale_that_already_arrived_live_is_a_duplicate(spark, loaded, landing, market):  # noqa: F811
    contract = loaded["sales_line"]
    root = landing.parent / "lake"
    tables = lake.Tables(contract, root)
    tables.create(spark)
    live = [encode(contract.avro_schema, r) for r in market.day(DAY).sales.slice(0, 3).to_pylist()]
    stream.process(kafka_batch(spark, live), 0, tables, "query", lookup_for(contract))
    files.load(spark, {"sales_line": contract}, landing, root)
    assert totals(spark, tables) == (105, 97, 8, 0)


def test_the_check_notices_a_missing_row(spark, loaded, landing):  # noqa: F811
    root = landing.parent / "lake"
    tables = lake.Tables(loaded["sales_line"], root)
    files.load(spark, {"sales_line": loaded["sales_line"]}, landing, root)
    spark.sql(f"DELETE FROM delta.`{tables.path('clean')}` WHERE receipt_id LIKE '20260812-0'")
    _, problems = lake.balance_files(spark, tables)
    assert len(problems) == 1
    assert "date=2026-08-12" in problems[0]


def test_broken_lines_in_a_list_are_quarantined(spark, loaded, tmp_path, market):  # noqa: F811
    contract = loaded["product_list"]
    path = tmp_path / "landing" / "product_list" / f"date={DAY}" / "product_list.csv"
    path.parent.mkdir(parents=True)
    pa_csv.write_csv(market.product_list(DAY).slice(0, 3), path)
    lines = path.read_text("utf-8").splitlines()
    bad = [lines[1].replace("P00001", "X1"), lines[2].replace(",250,", ",large,")]
    path.write_text("\n".join([*lines, *bad]) + "\n", "utf-8")
    root = tmp_path / "lake"
    tables = lake.Tables(contract, root)
    files.load(spark, {"product_list": contract}, tmp_path / "landing", root)
    assert totals(spark, tables) == (5, 3, 0, 2)
    rows = tables.read(spark, "quarantine").collect()
    reasons = sorted(r.reasons[0] for r in rows)
    assert reasons == ["pack_size_ml: missing", "product_id: breaks product_id_format"]
    # The value that could not be read is kept, not lost.
    assert any(b",large," in bytes(r.value) for r in rows)
    shutil.rmtree(root)
