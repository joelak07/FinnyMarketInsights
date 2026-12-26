"""Write the past as files, plus the answer key that later tests compare against."""

from __future__ import annotations

import json
import shutil
from datetime import date
from decimal import Decimal
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as pa_csv
import pyarrow.parquet as pq

from finny.market import DOUBLE_DELIVERY, HISTORY_START, LIVE_START, Market, days


def write_history(
    market: Market, root: Path, start: date = HISTORY_START, end: date = LIVE_START
) -> dict:
    """Write one file per source and day, and return the answer key."""
    landing = root / "landing"
    # A shorter run must not leave files from a longer one behind.
    shutil.rmtree(landing, ignore_errors=True)
    totals = []
    for day in days(start, end):
        events = market.day(day)
        sales = events.sales
        totals.append(day_totals(market, day, sales))
        if day == DOUBLE_DELIVERY["date"]:
            sales = pa.concat_tables([sales, _retailer_rows(market, sales)])
        _write_parquet(sales, landing / "sales_line", day)
        _write_parquet(events.reviews, landing / "product_review", day)
        _write_parquet(events.prices, landing / "price_change", day)
        write_product_list(market, root, day)

    stores = landing / "store_list"
    stores.mkdir(parents=True, exist_ok=True)
    pa_csv.write_csv(market.store_list(), stores / "store_list.csv")

    key = {
        "seed": market.seed,
        "lines_per_day": market.lines_per_day,
        "start": start,
        "end_exclusive": end,
        "planted_events": market.planted_events,
        "days": totals,
    }
    path = root / "answer_key" / "history.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(key, default=str, indent=1), encoding="utf-8")
    return key


def write_product_list(market: Market, root: Path, day: date) -> None:
    folder = root / "landing" / "product_list" / f"date={day}"
    folder.mkdir(parents=True, exist_ok=True)
    pa_csv.write_csv(market.product_list(day), folder / "product_list.csv")


def day_totals(market: Market, day: date, sales: pa.Table) -> dict:
    """The true figures for a day, before any fault is added."""
    signed = _signed_revenue(sales)
    brands = pa.array(market.brand).take(
        pc.index_in(sales["product_id"].combine_chunks(), pa.array(market.product_ids))
    )
    by_brand = (
        pa.table({"brand": brands, "revenue": signed})
        .group_by("brand")
        .aggregate([("revenue", "sum")])
    )
    return {
        "date": day,
        "sales_lines": sales.num_rows,
        "revenue": pc.sum(signed).as_py() or Decimal(0),
        "revenue_by_brand": dict(
            sorted(zip(*(by_brand[c].to_pylist() for c in ("brand", "revenue_sum")), strict=True))
        ),
    }


def _signed_revenue(sales: pa.Table) -> pa.Array:
    value = pc.multiply(sales["unit_price"], sales["quantity"].cast(pa.decimal128(19, 0)))
    signed = pc.if_else(pc.equal(sales["line_type"], "return"), pc.negate(value), value)
    return signed.combine_chunks()


def _retailer_rows(market: Market, sales: pa.Table) -> pa.Table:
    stores = market.store_list()
    own = stores.filter(pc.equal(stores["retailer_id"], DOUBLE_DELIVERY["retailer_id"]))
    return sales.filter(pc.is_in(sales["store_id"], own["store_id"].combine_chunks()))


def _write_parquet(table: pa.Table, folder: Path, day: date) -> None:
    target = folder / f"date={day}"
    target.mkdir(parents=True, exist_ok=True)
    pq.write_table(table, target / "part-0.parquet")
