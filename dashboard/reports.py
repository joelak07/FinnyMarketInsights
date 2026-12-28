"""Read the answer tables. The database user can only read, so no page can change anything."""

from __future__ import annotations

import os
from decimal import Decimal

import pandas as pd
import psycopg
import streamlit as st

POSTGRES = os.environ.get(
    "FINNY_DASHBOARD_POSTGRES", "postgresql://reader:reader@127.0.0.1:5433/finny"
)


@st.cache_data(ttl=60, show_spinner=False)
def query(sql: str, params: dict | None = None) -> pd.DataFrame:
    with psycopg.connect(POSTGRES, connect_timeout=5) as db:
        cursor = db.execute(sql, params)
        frame = pd.DataFrame(cursor.fetchall(), columns=[c.name for c in cursor.description])
    for name in frame.columns:
        if frame[name].map(lambda value: isinstance(value, Decimal)).any():
            frame[name] = frame[name].astype(float)
    return frame


def report_date():
    return query("SELECT report_date FROM core.report_day").iloc[0, 0]


def brands() -> pd.DataFrame:
    return query("SELECT brand, owner FROM marts.mart_brand_scorecard ORDER BY brand")


def categories() -> list[str]:
    found = query("SELECT DISTINCT category FROM marts.mart_brand_share ORDER BY category")
    return found["category"].tolist()


def scorecard() -> pd.DataFrame:
    return query("SELECT * FROM marts.mart_brand_scorecard ORDER BY revenue DESC")


def products() -> pd.DataFrame:
    return query("SELECT * FROM marts.mart_product_yoy WHERE brand != 'Unknown'")


def share(category: str, period_type: str) -> pd.DataFrame:
    return query(
        """
        SELECT * FROM marts.mart_brand_share
        WHERE category = %(category)s AND period_type = %(period_type)s
        ORDER BY period_start, brand
        """,
        {"category": category, "period_type": period_type},
    )


def places(kind: str) -> pd.DataFrame:
    """One row per country or per region."""
    table = {"country": "mart_country_scorecard", "region": "mart_region_scorecard"}[kind]
    return query(f"SELECT * FROM marts.{table} ORDER BY revenue DESC")


def place_brands(kind: str, place: str, category: str | None) -> pd.DataFrame:
    """Each brand's share in one country or region, this year and last."""
    column = {"country": "country", "region": "region"}[kind]
    return query(
        f"""
        WITH brands AS (
            SELECT brand, sum(revenue) AS revenue, sum(revenue_last_year) AS revenue_last_year
            FROM marts.mart_country_brands
            WHERE {column} = %(place)s
              AND (%(category)s::text IS NULL OR category = %(category)s)
            GROUP BY brand
        ), shares AS (
            SELECT *, revenue / sum(revenue) OVER () AS revenue_share,
                   revenue_last_year / sum(revenue_last_year) OVER () AS revenue_share_last_year
            FROM brands
        )
        SELECT *, 100 * (revenue_share - revenue_share_last_year) AS share_change_points
        FROM shares ORDER BY revenue DESC
        """,
        {"place": place, "category": category},
    )


def price_events() -> pd.DataFrame:
    """Price changes of a whole brand on one day, without rows blurred by a promotion's end."""
    return query("""
        SELECT brand, change_date, count(DISTINCT product_id) AS products,
               avg(price_change) AS price_change
        FROM marts.mart_price_impact
        WHERE NOT follows_promotion
        GROUP BY brand, change_date
        ORDER BY abs(avg(price_change)) DESC, change_date DESC, brand
    """)


def price_impact(brand: str, change_date) -> pd.DataFrame:
    return query(
        """
        SELECT * FROM marts.mart_price_impact
        WHERE brand = %(brand)s AND change_date = %(change_date)s AND NOT follows_promotion
        """,
        {"brand": brand, "change_date": change_date},
    )


def themes(brand: str, product_id: str | None) -> pd.DataFrame:
    return query(
        """
        SELECT month_start, theme, sum(reviews)::int AS reviews,
               sum(positive_reviews)::int AS positive, sum(negative_reviews)::int AS negative
        FROM marts.mart_review_themes
        WHERE brand = %(brand)s AND (%(product)s::text IS NULL OR product_id = %(product)s)
        GROUP BY month_start, theme ORDER BY month_start
        """,
        {"brand": brand, "product": product_id},
    )


def reviews(brand: str, product_id: str | None, theme: str, start, limit: int = 8) -> pd.DataFrame:
    """The latest poor reviews that mention a theme."""
    return query(
        """
        SELECT event_date, rating, product_name, review_text
        FROM core.fct_reviews JOIN core.dim_product USING (product_key)
        WHERE brand = %(brand)s
          AND (%(product)s::text IS NULL OR fct_reviews.product_id = %(product)s)
          AND %(theme)s = ANY(themes) AND rating <= 2 AND event_date >= %(start)s
        ORDER BY event_time DESC LIMIT %(limit)s
        """,
        {
            "brand": brand,
            "product": product_id,
            "theme": theme,
            "start": start,
            "limit": limit,
        },
    )
