"""Look up the figures of something that was named, such as Corvane's share and growth in India.

These questions need no model: the names and the figures are both known, so the query follows from
them. The model is only asked for the rest, such as "Which three products lost the most units?".
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field, replace

# The words for each figure. The longer ones come first, so that "revenue growth" isn't "revenue".
WORDS = {
    r"(?:market )?shares?": "market_share",
    r"units? growth|growth in units": "units_growth",
    r"(?:revenue |sales )?growth|growth in (?:revenue|sales)": "revenue_growth",
    r"revenues?|sales": "revenue",
    r"units(?: sold)?": "units",
    r"(?:average |customer )?ratings?|stars": "rating",
    r"return rates?|returns": "return_rate",
    r"price (?:level|index)": "price_index",
    r"(?:top|biggest) brand": "top_brand",
}
TITLES = {
    "market_share": "market share",
    "units_growth": "units growth",
    "revenue_growth": "revenue growth",
    "revenue": "revenue",
    "units": "units",
    "rating": "rating",
    "return_rate": "return rate",
    "price_index": "price level",
    "top_brand": "biggest brand",
}
SALES = ["revenue", "revenue_growth", "units", "units_growth", "market_share"]
KPIS = [*SALES, "rating", "return_rate"]
# What to show when no figure is named, as in "How is Corvane doing?": everything there is.
OVERVIEW = {
    "mart_brand_scorecard": KPIS,
    "mart_country_scorecard": [*SALES[:4], "rating", "return_rate", "top_brand"],
    "mart_region_scorecard": [*SALES[:4], "rating", "return_rate", "top_brand"],
    "mart_product_yoy": SALES[:4],
    "mart_country_brands": KPIS,
}
KNOWN = OVERVIEW | {"mart_brand_scorecard": [*KPIS, "price_index"]}


@dataclass
class Subject:
    """What the figures are about. With `every_brand`, it is each brand in the category or place."""

    brands: Sequence[str] = ()
    countries: Sequence[str] = ()
    regions: Sequence[str] = ()
    category: str | None = None
    product: str | None = None  # Its name
    every_brand: bool = False
    by: str = ""  # "country", "region" or "category", to list each of them

    def __bool__(self) -> bool:
        return bool(self.brands or self.countries or self.regions or self.category or self.product)

    def text(self) -> str:
        if self.product:
            return self.product
        if self.by:
            return f"{replace(self, by='').text()} by {self.by}".strip()
        what = " and ".join(self.brands) or ("each brand" if self.every_brand else "")
        places = " and ".join([*self.countries, *self.regions])
        if not what and not self.category:
            return places
        what = f"{what} {self.category or ''}".strip()
        return f"{what} in {places}" if places else what


@dataclass
class Lookup:
    table: str
    query: str = ""
    missing: list[str] = field(default_factory=list)


def named(text: str) -> tuple[list[str], str]:
    """The figures a text asks for, in its order, and the text without them."""
    found: dict[str, int] = {}
    for words, column in WORDS.items():
        for match in re.finditer(rf"\b(?:{words})\b", text, re.IGNORECASE):
            found[column] = min(found.get(column, len(text)), match.start())
        # Blanks keep the other positions the same.
        text = re.sub(rf"\b(?:{words})\b", lambda m: " " * len(m[0]), text, flags=re.IGNORECASE)
    return sorted(found, key=found.get), text


def titles(columns: Sequence[str]) -> str:
    said = [TITLES[column] for column in columns]
    return " and ".join(filter(None, [", ".join(said[:-1]), said[-1]]))


def look_up(about: Subject, wanted: Sequence[str]) -> Lookup:
    """The query for these figures, or for the main ones if none is wanted."""
    if "market_share" in wanted and not about.brands and not about.product:
        # A country has no market share of its own, so show the brands there.
        about.every_brand = about.every_brand or bool(
            (about.countries or about.regions) and not about.category
        )
    has_brands = bool(about.brands or about.every_brand)
    places = bool(about.countries or about.regions or about.by)
    if about.product:
        table = "mart_product_yoy"
    elif about.category or about.by == "category" or (places and has_brands):
        table = "mart_country_brands"
    elif places:
        country = about.countries or about.by == "country"
        table = "mart_country_scorecard" if country else "mart_region_scorecard"
    else:
        table = "mart_brand_scorecard"
    columns = [c for c in wanted or OVERVIEW[table] if c in KNOWN[table]]
    found = Lookup(table, missing=[c for c in wanted if c not in columns])
    if columns:
        sales = table == "mart_country_brands"
        found.query = _sales(about, columns) if sales else _scorecard(table, about, columns)
    return found


def _scorecard(table: str, about: Subject, columns: list[str]) -> str:
    key, chosen = {
        "mart_product_yoy": ("product_name", [about.product]),
        "mart_brand_scorecard": ("brand", about.brands),
        "mart_country_scorecard": ("country", about.countries),
        "mart_region_scorecard": ("region", about.regions),
    }[table]
    shown = []
    for column in columns:
        if table == "mart_brand_scorecard" and column in ("units", "units_growth"):
            figure = "sum(units)"
            figure += " / nullif(sum(units_last_year), 0) - 1" if column == "units_growth" else ""
            column = (
                f"(SELECT {figure} FROM mart_brand_share AS share WHERE period_type = "
                f"'year to date' AND share.brand = {table}.brand) AS {column}"
            )
        shown.append(column)
        if column == "market_share":
            shown.append("share_change_points")
    where = f" WHERE {listed(key, chosen)}" if chosen else ""
    return f"SELECT {key}, {', '.join(shown)} FROM {table}{where} ORDER BY {columns[0]} DESC"


def _sales(about: Subject, columns: list[str]) -> str:
    """Sums over the rows of a brand or category. The others are needed for the market share, so
    the ones asked for are only picked at the end."""
    by_brand = bool(about.brands or about.every_brand)
    what = "brand" if by_brand else "category"
    several = len([*about.countries, *about.regions]) > 1
    split = about.by or (several and ("country" if about.countries else "region")) or what
    keys = what if split == what else f"{split}, {what}"
    over = "OVER ()" if split == what else f"OVER (PARTITION BY {split})"
    # The name of a single brand would be the same on every row.
    single = split != what and (len(about.brands) == 1 or (not by_brand and about.category))
    figures = {
        "revenue": "revenue",
        "revenue_growth": "revenue / nullif(revenue_before, 0) - 1 AS revenue_growth",
        "units": "units",
        "units_growth": "units / nullif(units_before, 0) - 1 AS units_growth",
        "market_share": "revenue / nullif(market, 0) AS market_share,\n  100 * (revenue / "
        "nullif(market, 0) - revenue_before / nullif(market_before, 0)) AS share_change_points",
        "rating": "stars / nullif(reviews, 0) AS rating",
        "return_rate": "units_returned / nullif(units_sold, 0) AS return_rate",
    }
    where = [listed("category", [about.category])] if by_brand and about.category else []
    where += [
        listed(column, values)
        for column, values in (("country", about.countries), ("region", about.regions))
        if values
    ]
    last = about.brands if by_brand else [about.category] if about.category else []
    return (
        f"SELECT {split if single else keys}, {', '.join(figures[c] for c in columns)}\n"
        f"FROM (\n  SELECT {keys},\n"
        "    sum(revenue) AS revenue, sum(revenue_last_year) AS revenue_before,\n"
        "    sum(units) AS units, sum(units_last_year) AS units_before,\n"
        "    sum(units_sold) AS units_sold, sum(units_returned) AS units_returned,\n"
        "    sum(stars) AS stars, sum(reviews) AS reviews,\n"
        f"    sum(sum(revenue)) {over} AS market,\n"
        f"    sum(sum(revenue_last_year)) {over} AS market_before\n"
        f"  FROM mart_country_brands{' WHERE ' + ' AND '.join(where) if where else ''}\n"
        f"  GROUP BY {keys}\n) AS sales{chr(10) + 'WHERE ' + listed(what, last) if last else ''}\n"
        f"ORDER BY {columns[0]} DESC"
    )


def listed(column: str, values: Sequence[str]) -> str:
    quoted = ("'" + value.replace("'", "''") + "'" for value in values)
    return f"{column} IN ({', '.join(quoted)})"
