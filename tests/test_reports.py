"""Check the finished reports against the answer key.

Needs Postgres with the full history loaded: uv run pytest -m reports
"""

import json
import os
from datetime import date
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest
from psycopg.rows import dict_row

pytestmark = pytest.mark.reports

DATA = os.environ.get("FINNY_DATA", "data")
POSTGRES = os.environ.get("FINNY_POSTGRES", "postgresql://finny:finny@127.0.0.1:5433/finny")
KEY = Path(DATA, "answer_key/history.json")


@pytest.fixture(scope="module")
def db():
    with psycopg.connect(POSTGRES, row_factory=dict_row, autocommit=True) as connection:
        yield connection


@pytest.fixture(scope="module")
def key():
    return json.loads(KEY.read_text("utf-8"))


@pytest.fixture(scope="module")
def planted(key):
    return key["planted_events"]


def test_every_day_of_history_matches_the_answer_key(db, key):
    rows = db.execute("""
        SELECT event_date, brand, sum(lines) AS lines, sum(revenue) AS revenue
        FROM core.agg_sales_daily JOIN core.dim_product USING (product_key)
        WHERE event_date < '2026-10-01'
        GROUP BY event_date, brand
    """)
    found: dict = {}
    for row in rows:
        day = found.setdefault(str(row["event_date"]), {"lines": 0, "brands": {}})
        day["lines"] += row["lines"]
        day["brands"][row["brand"]] = row["revenue"]
    # Late sales injected by hand can fall in September. The key doesn't know about them.
    injected = set()
    log = Path(DATA, "answer_key/injected.jsonl")
    if log.exists():
        injected = {json.loads(line)["event_day"] for line in log.read_text("utf-8").splitlines()}
    expected = {
        day["date"]: {
            "lines": day["sales_lines"],
            "brands": {brand: Decimal(value) for brand, value in day["revenue_by_brand"].items()},
        }
        for day in key["days"]
        if day["date"] not in injected
    }
    assert len(expected) > 600
    assert {day: found.get(day) for day in expected} == expected


def test_every_country_matches_the_answer_key(db, key):
    """Only whole months of history, because live and injected sales fall in later ones."""
    expected: dict = {}
    for day in key["days"]:
        if day["date"] < "2026-09":
            month = expected.setdefault(day["date"][:7], {})
            for country, revenue in day["revenue_by_country"].items():
                month[country] = month.get(country, 0) + Decimal(revenue)
    found: dict = {}
    for row in db.execute("""
        SELECT to_char(month_start, 'YYYY-MM') AS month, country, sum(revenue) AS revenue
        FROM core.agg_country_monthly WHERE month_start < '2026-09-01' GROUP BY 1, 2
    """):
        found.setdefault(row["month"], {})[row["country"]] = row["revenue"]
    assert len(expected) == 20
    assert found == expected


def test_the_push_takes_share_only_in_its_region(db, planted):
    event = planted["region_push"]
    rows = db.execute(
        """
        SELECT region, sum(revenue) FILTER (WHERE brand = %(brand)s AND month_start >= %(date)s)
                   / sum(revenue) FILTER (WHERE month_start >= %(date)s) AS after,
               sum(revenue) FILTER (WHERE brand = %(brand)s AND month_start < %(date)s)
                   / sum(revenue) FILTER (WHERE month_start < %(date)s) AS before
        FROM core.agg_country_monthly GROUP BY region
        """,
        event,
    ).fetchall()
    assert len(rows) == 7
    for row in rows:
        if row["region"] == event["region"]:
            assert row["after"] > Decimal("1.5") * row["before"]
        else:
            assert row["after"] < Decimal("1.15") * row["before"], row["region"]


def test_price_rise_costs_the_brand_market_share(db, planted):
    event = planted["price_rise"]
    rows = db.execute(
        """
        SELECT category, period_start >= %(day)s AS after,
               sum(units) / sum(sum(units)) OVER (PARTITION BY category, period_start >= %(day)s)
                   AS share, brand
        FROM marts.mart_brand_share
        WHERE period_type = 'month'
          AND period_start >= %(day)s::date - interval '2 months'
          AND period_start < %(day)s::date + interval '2 months'
        GROUP BY category, brand, after
        """,
        {"day": event["date"]},
    ).fetchall()
    share = {(r["category"], r["after"]): r["share"] for r in rows if r["brand"] == event["brand"]}
    for category in {category for category, _ in share}:
        assert share[category, True] < share[category, False], category

    # The price table must also show it as a 12% rise that sold fewer units than its rivals.
    impact = db.execute(
        """
        SELECT count(*) AS changes, avg(price_change) AS rise,
               sum(units_after) / sum(units_before) - 1 AS own,
               sum(others_units_after) / sum(others_units_before) - 1 AS others
        FROM marts.mart_price_impact
        WHERE brand = %s AND change_date = %s AND NOT follows_promotion
        """,
        [event["brand"], event["date"]],
    ).fetchone()
    assert impact["changes"] > 50
    assert abs(float(impact["rise"]) - event["increase"]) < 0.005
    assert impact["own"] < impact["others"] - Decimal("0.10")


def test_recipe_change_lowers_ratings_and_raises_scent_complaints(db, planted):
    event = planted["recipe_change"]
    rows = db.execute(
        """
        SELECT event_date >= %s AS after, avg(rating) AS rating,
               avg((rating <= 3 AND 'scent' = ANY(themes))::int) AS scent_complaints
        FROM core.fct_reviews WHERE product_id = %s GROUP BY after ORDER BY after
        """,
        [event["date"], event["product_id"]],
    ).fetchall()
    before, after = rows
    assert after["rating"] < before["rating"] - 1
    assert after["scent_complaints"] > 3 * before["scent_complaints"]

    # In the analyst's table, scent must be this product's most common complaint.
    top = db.execute(
        """
        SELECT theme FROM marts.mart_review_themes
        WHERE product_id = %s AND month_start >= %s
        GROUP BY theme ORDER BY sum(negative_reviews) DESC LIMIT 1
        """,
        [event["product_id"], event["date"]],
    ).fetchone()
    assert top["theme"] == "scent"

    returns = db.execute(
        """
        SELECT event_date >= %s AS after, sum(units_returned)::numeric / sum(units_sold) AS rate
        FROM core.agg_sales_daily WHERE product_id = %s GROUP BY after ORDER BY after
        """,
        [event["date"], event["product_id"]],
    ).fetchall()
    assert returns[1]["rate"] > 2 * returns[0]["rate"]


def test_launched_sunscreen_takes_share_and_is_not_shown_as_growth(db, planted):
    event = planted["launch"]
    rows = db.execute(
        """
        SELECT period_start, revenue_share FROM marts.mart_brand_share
        WHERE period_type = 'month' AND brand = %s AND category = %s ORDER BY period_start
        """,
        [event["brand"], event["category"]],
    ).fetchall()
    # The brand sold no sunscreen before the launch, so there may be no earlier rows at all.
    before = [r for r in rows if r["period_start"] < date.fromisoformat(event["date"])]
    after = [r for r in rows if r["period_start"] >= date.fromisoformat(event["date"])]
    assert all(not r["revenue_share"] for r in before)
    assert after and all(r["revenue_share"] > Decimal("0.10") for r in after)

    products = db.execute(
        "SELECT * FROM marts.mart_product_yoy WHERE product_id = ANY(%s)", [event["product_ids"]]
    ).fetchall()
    assert len(products) == event["products"]
    assert all(p["is_new"] and p["revenue_growth"] is None for p in products)


def test_moving_a_product_does_not_look_like_growth(db, planted):
    event = planted["category_move"]
    history = db.execute(
        "SELECT category, valid_from FROM core.dim_product WHERE product_id = %s ORDER BY 2",
        [event["product_id"]],
    ).fetchall()
    assert [r["category"] for r in history] == [event["from"], event["to"]]
    assert str(history[1]["valid_from"]) == event["date"]

    # The careless way uses the category at the time of the sale. The report must not.
    row = db.execute(
        """
        SELECT sum(revenue) FILTER (WHERE comparison = 'this year')
                 / sum(revenue) FILTER (WHERE comparison = 'last year') - 1 AS careless
        FROM core.sales_by_day WHERE brand = %(brand)s AND category_at_sale = %(to)s
        """,
        event,
    ).fetchone()
    report = db.execute(
        """
        SELECT revenue / revenue_last_year - 1 AS growth FROM marts.mart_brand_share
        WHERE period_type = 'year to date' AND category = %(to)s AND brand = %(brand)s
        """,
        event,
    ).fetchone()
    assert row["careless"] > report["growth"] + Decimal("0.10")
    product = db.execute(
        "SELECT category, revenue_last_year FROM marts.mart_product_yoy WHERE product_id = %s",
        [event["product_id"]],
    ).fetchone()
    assert product["category"] == event["to"]
    assert product["revenue_last_year"] > 0


def test_double_delivery_is_counted_once(db, key, planted):
    day = planted["double_delivery"]["date"]
    expected = next(d for d in key["days"] if d["date"] == day)
    row = db.execute(
        "SELECT sum(lines) AS lines, sum(revenue) AS revenue FROM core.agg_sales_daily"
        " WHERE event_date = %s",
        [day],
    ).fetchone()
    assert (row["lines"], row["revenue"]) == (expected["sales_lines"], Decimal(expected["revenue"]))
