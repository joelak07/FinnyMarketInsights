"""Find reviews by meaning.

Many reviews share the same words, so each different text is indexed once. With so few texts,
comparing the question with every one of them is fast, and it never misses the best match.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import date

import psycopg
from psycopg.rows import dict_row

from finny.assistant import ollama

OWNER = os.environ.get("FINNY_POSTGRES", "postgresql://finny:finny@127.0.0.1:5433/finny")
READER = os.environ.get(
    "FINNY_DASHBOARD_POSTGRES", "postgresql://reader:reader@127.0.0.1:5433/finny"
)
STARS = {"low": (1, 2), "high": (4, 5), "any": (1, 5)}

_SETUP = """
CREATE EXTENSION IF NOT EXISTS vector;
CREATE SCHEMA IF NOT EXISTS search;
CREATE TABLE IF NOT EXISTS search.review_text (
    review_text text PRIMARY KEY, model text NOT NULL, embedding vector NOT NULL
);
GRANT USAGE ON SCHEMA search TO reader;
GRANT SELECT ON search.review_text TO reader;
"""


@dataclass(frozen=True)
class Filter:
    brand: str | None = None
    category: str | None = None
    product_id: str | None = None
    stars: str = "any"
    country: str | None = None
    region: str | None = None


@dataclass
class Found:
    since: date | None = None
    total: int = 0  # All reviews that pass the filter, not only the ones shown.
    themes: list[tuple[str, int]] = field(default_factory=list)
    reviews: list[dict] = field(default_factory=list)


def index(batch: int = 128) -> int:
    """Add the texts that are new. Running it again changes nothing."""
    with psycopg.connect(OWNER) as db:
        db.execute(_SETUP)
        model = ollama.EMBEDDING_MODEL
        db.execute("DELETE FROM search.review_text WHERE model != %s", [model])
        found = db.execute("""
            SELECT DISTINCT review_text FROM core.fct_reviews
            EXCEPT SELECT review_text FROM search.review_text
            ORDER BY 1
        """).fetchall()
        new = [text for (text,) in found]
        for start in range(0, len(new), batch):
            texts = new[start : start + batch]
            rows = [
                (text, model, str(vector))
                for text, vector in zip(texts, ollama.embed(texts), strict=True)
            ]
            with db.cursor() as cursor:
                cursor.executemany("INSERT INTO search.review_text VALUES (%s, %s, %s)", rows)
            db.commit()
    print(f"{len(new)} new review texts indexed")
    return len(new)


_MATCHING = """
    WITH matching AS (
        SELECT review_id, event_time, event_date, rating, review_text, themes,
               product_name, brand, category, product_id, country
        FROM core.fct_reviews JOIN core.dim_product USING (product_id)
        CROSS JOIN core.report_day
        WHERE is_current AND event_date BETWEEN date_trunc('year', report_date) AND report_date
          AND rating BETWEEN %(low)s AND %(high)s
          AND (%(brand)s::text IS NULL OR brand = %(brand)s)
          AND (%(category)s::text IS NULL OR category = %(category)s)
          AND (%(product_id)s::text IS NULL OR product_id = %(product_id)s)
          AND (%(country)s::text IS NULL OR country = %(country)s)
          AND (%(region)s::text IS NULL OR country IN (
              SELECT dim_store.country FROM core.dim_store WHERE dim_store.region = %(region)s))
    )
"""


def search(topic: str, wanted: Filter, limit: int = 6) -> Found:
    """This year's reviews closest to the topic. Each text appears once, in its latest review."""
    low, high = STARS[wanted.stars]
    values = {
        "low": low,
        "high": high,
        "brand": wanted.brand,
        "category": wanted.category,
        "product_id": wanted.product_id,
        "country": wanted.country,
        "region": wanted.region,
        "topic": str(ollama.embed([topic])[0]),
        "limit": limit,
    }
    with psycopg.connect(READER, row_factory=dict_row, connect_timeout=5) as db:
        found = Found(since=_year_start(db))
        found.total = db.execute(
            _MATCHING + "SELECT count(*) AS n FROM matching", values
        ).fetchone()["n"]
        themes = db.execute(
            _MATCHING
            + """
            SELECT theme, count(*) AS n FROM matching, unnest(themes) AS theme
            GROUP BY theme ORDER BY n DESC, theme
            """,
            values,
        )
        found.themes = [(row["theme"], row["n"]) for row in themes]
        found.reviews = db.execute(
            _MATCHING
            + """
            , latest AS (
                SELECT DISTINCT ON (review_text) *, count(*) OVER (PARTITION BY review_text) AS same
                FROM matching ORDER BY review_text, event_time DESC
            )
            SELECT latest.* FROM latest JOIN search.review_text USING (review_text)
            ORDER BY embedding <=> %(topic)s::vector, review_text LIMIT %(limit)s
            """,
            values,
        ).fetchall()
    return found


def _year_start(db: psycopg.Connection) -> date:
    row = db.execute("SELECT date_trunc('year', report_date)::date AS d FROM core.report_day")
    return row.fetchone()["d"]
