"""Rank, list and count brands, products and places, such as "Which two sunscreens sold the most?".

The question model often ranks or counts the wrong thing. These questions follow fixed patterns, so
the query is made from their words. Every word has to be understood. If one isn't, there is no query
and the model gets the question instead.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

from finny.assistant.measures import listed

NUMBERS = "one two three four five six seven eight nine ten".split()
LISTED_ROWS = 20  # As many as the page shows without scrolling.

ENTITIES = {
    "owner": r"compan(?:y|ies)|(?:brand )?owners?",
    "brand": r"brands?",
    "product_name": r"products?|items?",
    "category": r"categor(?:y|ies)|product types?",
    "country": r"countr(?:y|ies)",
    "region": r"regions?|parts? of the world",
}
HIGH = r"most|highest|best|largest|biggest|top|fastest|strongest|greatest|leads?|leading"
LOW = r"least|lowest|worst|smallest|fewest|slowest|weakest|poorest"
# Said with "revenue" or "units", these mean an amount. The other words mean a percentage.
GAINED = r"gain(?:s|ed|ing)?|add(?:s|ed)?"
LOST = r"los(?:e|es|ing|t)"
ROSE = (
    r"gr[eo]w(?:s|n|ing)?|growth|r(?:o|i)se[sn]?|rising|increas(?:e|es|ed|ing)|improv(?:e|es|ed|ing)"
    r"|(?:sold|earned|made|sell|earn|make) more"
)
FELL = (
    r"f[ae]ll(?:s|en|ing)?|dropp?(?:s|ed|ing)?|declin(?:e|es|ed|ing)|shr[aiu]nk(?:s|ing)?"
    r"|decreas(?:e|es|ed|ing)|(?:sold|earned|made|sell|earn|make) (?:less|fewer)"
)
MEASURES = {
    "price_index": r"expensive|price level|priced|dearest",
    "market_share": r"(?:market )?shares?",
    "return_rate": r"return rates?|returns?|returned",
    "rating": r"(?:customer |average )?ratings?|rated|satisfied|happiest|stars",
    "units": r"units?(?: sales| sold)?|by volume",
    "revenue": r"revenues?|sales|money|turnover|earn(?:s|ed|ing)?|brings? in|brought in"
    r"|ma(?:kes?|de)",
    "reviews": r"reviews|reviewed",
}
SELLING = r"(?:best|top)[- ]sell(?:ing|ers?)|sell(?:s|ing)?|sold"
THEMES = {
    "scent": r"scents?|smells?|fragrance",
    "texture": r"texture|greas(?:y|e)|stick(?:y|iness)",
    "results": r"results|effect(?:iveness)?",
    "value": r"value(?: for money)?|(?:the )?price",
    "packaging": r"packaging|bottles?|pumps?|caps?|leak(?:s|ing|age)?",
    "skin feel": r"skin(?: feel| irritation)?|irritation|rash(?:es)?",
}
PRICE_CHANGE = re.compile(
    r"\bprice[- ](?:(changes?)|(rises?|increases?|hikes?)|(cuts?|decreases?|drops?|reductions?))\b"
)
STOP = set(
    "a an the is are was were be been do does did has have had in of for by to with on at from its "
    "their it s there that this those these each_ and_ us we so far now current currently our "
    "got get gets whose what which who name list show me give "
    "please year among all percent percentage".split()
)


@dataclass
class Scope:
    """What the question names. Its text comes without these names."""

    brands: Sequence[str] = ()
    owners: Sequence[str] = ()
    countries: Sequence[str] = ()
    regions: Sequence[str] = ()
    category: str | None = None
    product: str | None = None
    month: date | None = None

    def where(self, *columns: str) -> list[str]:
        values = {
            "brand": self.brands,
            "owner": self.owners,
            "country": self.countries,
            "region": self.regions,
            "category": [self.category] if self.category else [],
            "product_name": [self.product] if self.product else [],
        }
        return [listed(column, values[column]) for column in columns if values[column]]


@dataclass
class Query:
    table: str
    sql: str
    note: str = ""


@dataclass
class _Words:
    """The text, and what is still to be understood of it."""

    text: str
    this_year: bool = False

    def take(self, words: str) -> str:
        """Remove every place where these words are, and give the first."""
        found = re.search(rf"\b(?:{words})\b", self.text)
        if not found:
            return ""
        self.text = re.sub(rf"\b(?:{words})\b", " ", self.text)
        return found[0]

    def rest(self) -> set[str]:
        return set(re.findall(r"[a-z0-9]+", self.text)) - STOP


def find(text: str, scope: Scope, year: int) -> Query | None:
    """The query for a question without its names, or None if it isn't of a known kind."""
    words = _Words(" ".join(re.sub(r"[^a-z0-9%_\- ]", " ", text.lower()).split()))
    words.this_year = bool(words.take(rf"in {year}|this year|year to date"))
    if PRICE_CHANGE.search(words.text):
        return _price_changes(words, scope, year)
    if re.match(r"how many .*(reviews|complaints)\b", words.text):
        return _review_count(words, scope, year)
    if re.match(r"how (many units|much)\b", words.text):
        return _total(words, scope)
    counting = bool(re.match(r"how many\b", words.text))
    opener = r"(?:in |for )?(?:which|what|name|list|show)\b"
    if not counting and not re.match(opener, words.text):
        return None
    words.take("how many")
    entity, several = _entity(words, scope)
    if not entity:
        return None
    limit = _number(words)
    if counting:
        return _count(words, scope, entity) if not limit else None
    if several and not limit and (found := _list(words, scope, entity)):
        return found
    return _ranking(words, scope, entity, limit, several)


def _entity(words: _Words, scope: Scope) -> tuple[str, bool]:
    """What is ranked or counted, and if it is more than one."""
    found = [
        (match.start(), name, match[0])
        for name, said in ENTITIES.items()
        if (match := re.search(rf"\b(?:{said})\b", words.text))
    ]
    if found:
        _, name, said = min(found)
        words.text = re.sub(rf"\b{said}\b", " ", words.text, count=1)
        words.take("category_s?(?: categor(?:y|ies))?")
        return name, said.endswith("s")
    # "Which shampoo" and "how many sunscreens" are about products.
    if scope.category and (said := words.take("category_s?")):
        return "product_name", said.endswith("s")
    return "", False


def _number(words: _Words) -> int:
    said = words.take("|".join([*NUMBERS, r"[1-9]|1\d|20"]))
    return (NUMBERS.index(said) + 1 if said in NUMBERS else int(said)) if said else 0


def _measure(words: _Words) -> tuple[str, str, bool]:
    """The figure, "up" or "down" if it is about a change, and if that change is an amount."""
    dollars = bool(words.take(r"in (?:us )?dollars|in usd|in absolute terms"))
    compared = (
        r"(?:than|since|from|over|compared (?:with|to)|versus|vs|against|on) "
        r"(?:it did |they did |it was )?(?:the )?(?:last|previous|prior) year|year on year"
    )
    compared = bool(words.take(compared))
    last = bool(words.take("last year"))
    improved = "improv" in words.text
    up, down = bool(words.take(ROSE)), bool(words.take(FELL))
    gained, lost = bool(words.take(GAINED)), bool(words.take(LOST))
    measures = [name for name, said in MEASURES.items() if words.take(said)]
    percent = bool(re.search(r"\bpercent(?:age)?\b|%", words.text))
    sells = bool(words.take(SELLING))
    change = "down" if down or lost else "up" if up or gained else ""
    if (up or gained) and (down or lost) or (compared and not change) or (last and change):
        return "", "", False
    # "Lost the most unit sales" names units as well as sales.
    if "units" in measures and "revenue" in measures:
        measures.remove("revenue")
    if len(measures) > 1:
        return "", "", False
    if not measures and not (sells or change or dollars):
        return "", "", False
    measure = measures[0] if measures else "revenue"
    if measure == "return_rate" and improved:
        change = "down"  # Fewer returns are better.
    if last:
        if measure not in ("revenue", "units"):
            return "", "", False
        measure += "_last_year"
    amount = (dollars or ((gained or lost) and bool(measures))) and not percent
    return measure, change, amount


def _expression(measure: str, change: str, amount: bool, summed: bool) -> tuple[str, str] | None:
    """The SQL of a figure and its name. `summed` is for tables with several rows per name."""

    def total(column: str) -> str:
        return f"sum({column})" if summed else column

    if measure in ("revenue", "units") and change:
        now, before = total(measure), total(f"{measure}_last_year")
        if amount:
            return f"{now} - {before}", f"{measure}_difference"
        return f"1.0 * {now} / nullif({before}, 0) - 1", f"{measure}_growth"
    if measure in ("revenue", "units", "revenue_last_year", "units_last_year"):
        return total(measure), measure
    if change or not summed:
        return None
    return {
        "rating": ("1.0 * sum(stars) / nullif(sum(reviews), 0)", "rating"),
        "return_rate": ("1.0 * sum(units_returned) / nullif(sum(units_sold), 0)", "return_rate"),
        "reviews": ("sum(reviews)", "reviews"),
    }.get(measure)


def _source(scope: Scope, entity: str, measure: str, change: str, amount: bool) -> Query | None:
    """A query with the name and the figure of every brand, product or place in the scope."""
    if entity == "product_name":
        if scope.countries or scope.regions or scope.month:
            return None
        if measure not in ("revenue", "units", "revenue_last_year", "units_last_year"):
            return None
        figure = _expression(measure, change, amount, summed=False)
        where = ["brand != 'Unknown'", *scope.where("brand", "owner", "category", "product_name")]
        if change and not amount:
            where.append("NOT is_new")
        return _select("mart_product_yoy", entity, figure, where)
    if scope.product:
        return None

    plain = not (scope.countries or scope.regions or scope.category or scope.month)
    if measure == "price_index" or (change and measure in ("rating", "return_rate")):
        if not plain or entity != "brand" or (measure == "price_index" and change):
            return None
        figure = (measure, measure)
        if change:
            figure = (f"{measure} - {measure}_last_year", f"{measure}_change")
        return _select("mart_brand_scorecard", entity, figure, scope.where("brand", "owner"))

    table = "mart_country_brands"
    where = scope.where("country", "region", "category")
    if scope.month:
        local = scope.countries or scope.regions or entity in ("country", "region")
        table = "mart_country_months" if local else "mart_brand_share"
        if change or measure not in ("revenue", "units", "market_share"):
            return None
        where.append(f"period_start = '{scope.month}'")
        where += [] if local else ["period_type = 'month'"]
    owners = "(SELECT brand, owner FROM mart_brand_scorecard) AS owners"
    joined = f"{table} JOIN {owners} USING (brand)" if entity == "owner" or scope.owners else table
    chosen = scope.where("brand", "owner")
    if measure != "market_share":
        figure = _expression(measure, change, amount, summed=True)
        query = figure and _select(joined, entity, figure, where + chosen, grouped=True)
        return query and Query(table, query.sql)

    def share(column: str) -> str:
        if entity in ("brand", "owner"):
            return f"sum({column}) / nullif(sum(sum({column})) OVER (), 0)"
        if chosen:  # How much of a country's sales one brand has.
            part = f"sum({column}) FILTER (WHERE {' AND '.join(chosen)})"
            return f"{part} / nullif(sum({column}), 0)"
        return f"sum({column}) / nullif(sum(sum({column})) OVER (), 0)"

    figure = (share("revenue"), "market_share")
    if change:
        figure = (
            f"100 * ({share('revenue')} - {share('revenue_last_year')})",
            "share_change_points",
        )
    query = _select(joined, entity, figure, where, grouped=True)
    if chosen and entity in ("brand", "owner"):
        # The other brands are needed for the total, so these are only picked now.
        own = scope.where(entity)
        if len(own) < len(chosen):
            return None
        query.sql = f"SELECT * FROM (\n{query.sql}\n) AS shares WHERE {' AND '.join(own)}"
    return Query(table, query.sql)


def _select(table, entity, figure, where, grouped=False) -> Query:
    sql = f"SELECT {entity}, {figure[0]} AS {figure[1]}\nFROM {table}"
    sql += f"\nWHERE {' AND '.join(where)}" if where else ""
    return Query(table, sql + (f"\nGROUP BY {entity}" if grouped else ""))


def _ranking(words, scope, entity, limit, several) -> Query | None:
    """ "Which brand sells the most?" and "which products fell?"."""
    new = entity == "product_name" and bool(words.take("new"))
    if new:
        if limit or words.rest() - {"launched"}:
            return None
        where = ["is_new", "brand != 'Unknown'", *scope.where("brand", "owner", "category")]
        columns = "product_name, launch_date, revenue"
        sql = f"SELECT {columns}\nFROM mart_product_yoy\nWHERE {' AND '.join(where)}"
        return Query("mart_product_yoy", f"{sql}\nORDER BY launch_date DESC, product_name")

    words.take("for what (?:it|they) sells?|for (?:its|their) size")
    cheap = bool(words.take("cheapest|least expensive"))
    dear = bool(re.search(r"\b(?:expensive|dearest)\b", words.text))
    best_seller = bool(re.search(r"\b(?:best|top)[- ]sell", words.text))
    if cheap:
        measure, change, amount = "price_index", "", False
    else:
        measure, change, amount = _measure(words)
    high, low = words.take(HIGH) or best_seller or dear, words.take(LOW) or cheap
    good = re.fullmatch("best|worst", str(high or low)) and measure == "return_rate"
    if not measure:
        if high in ("top", "biggest", "largest", "leading", "leads", "lead") or low == "smallest":
            measure = "revenue"  # "The biggest brand"
        else:
            return None
    if words.rest() or (high and low):
        return None
    found = _source(scope, entity, measure, change, amount)
    if not found:
        return None
    name = re.search(r" AS (\w+)\nFROM", found.sql)[1]
    if not (high or low):
        # "Which products fell?" asks for all those that did.
        if not change or limit:
            return None
        sign = "<" if change == "down" else ">"
        order = "" if change == "down" else " DESC"
        return _outer(found, f"WHERE {name} {sign} 0\nORDER BY {name}{order}")
    if change == "down" and low:
        return None  # "Fell the least" can mean two things.
    upwards = bool(low) or change == "down"
    upwards = not upwards if good else upwards
    rows = limit or (LISTED_ROWS if several else 1)
    order = f"ORDER BY {name}{'' if upwards else ' DESC'}, {entity} LIMIT {rows}"
    # Who "lost the most" has lost something.
    only = "< 0" if change == "down" else "IS NOT NULL"
    return _outer(found, f"WHERE {name} {only}\n{order}")


def _list(words, scope, entity) -> Query | None:
    """ "What sunscreens are on sale?" and "list all brands": each of them, the biggest first."""
    plain = _Words(words.text)
    plain.take("on sale|available|(?:on|in) (?:the|this) (?:market|range)|exist|you|know|can|see")
    plain.take("sells?|sold|have|has|offers?|makes?|owns?|different|every")
    if plain.rest() or scope.month or scope.product:
        return None
    figures = "revenue, revenue_growth"
    if entity == "product_name":
        if scope.countries or scope.regions:
            return None
        table, grouped = "mart_product_yoy", ""
        where = ["brand != 'Unknown'", *scope.where("brand", "owner", "category")]
    else:
        table, grouped = "mart_country_brands", f"\nGROUP BY {entity}"
        where = scope.where("country", "region", "category", "brand", "owner")
        growth = _expression("revenue", "up", amount=False, summed=True)[0]
        figures = f"sum(revenue) AS revenue, {growth} AS revenue_growth"
    source = table
    if table == "mart_country_brands" and (entity == "owner" or scope.owners):
        source += " JOIN (SELECT brand, owner FROM mart_brand_scorecard) AS owners USING (brand)"
    sql = f"SELECT {entity}, {figures}\nFROM {source}"
    sql += f"\nWHERE {' AND '.join(where)}" if where else ""
    note = "This year so far, the biggest first."
    return Query(table, f"{sql}{grouped}\nORDER BY revenue DESC, {entity}", note)


def _outer(found: Query, rest: str) -> Query:
    return Query(found.table, f"SELECT * FROM (\n{found.sql}\n) AS listed\n{rest}", found.note)


def _count(words, scope, entity) -> Query | None:
    """ "How many sunscreens are there?" and "how many brands grew?"."""
    columns = {"product_name": "products", "owner": "companies", "category": "categories"}
    name = columns.get(entity, {"country": "countries"}.get(entity, f"{entity}s"))
    if entity == "product_name":
        new = bool(words.take("new"))
        on_sale = bool(words.take("on sale|available|on the market|in the market|in the range"))
        plain = _Words(words.text)
        plain.take("sell|sells|have|has|offer|offers|make|makes|sold")
        if not plain.rest():
            if scope.countries or scope.regions or scope.month:
                return None
            where = ["brand != 'Unknown'", *scope.where("brand", "owner", "category")]
            where += ["is_new"] if new else []
            sql = f"SELECT count(*) AS {name}\nFROM mart_product_yoy\nWHERE {' AND '.join(where)}"
            return Query("mart_product_yoy", sql)
        if new or on_sale:
            return None
    if average := words.take(r"(?:above|below|over|under) (?:the )?(?:market |category )?average"):
        measure, _, _ = _measure(words)
        words.take("price[sd]?")
        if measure not in ("price_index", "") or words.rest() or entity != "brand":
            return None
        if scope.category or scope.countries or scope.regions or scope.month:
            return None
        sign = ">" if average.startswith(("above", "over")) else "<"
        where = [f"price_index {sign} 1", *scope.where("brand", "owner")]
        sql = f"SELECT count(*) AS {name}\nFROM mart_brand_scorecard\nWHERE {' AND '.join(where)}"
        return Query("mart_brand_scorecard", sql)
    measure, change, amount = _measure(words)
    if not change or words.rest():
        return None
    found = _source(scope, entity, measure, change, amount)
    if not found:
        return None
    figure = re.search(r" AS (\w+)\nFROM", found.sql)[1]
    sign = "<" if change == "down" else ">"
    return Query(
        found.table,
        f"SELECT count(*) AS {name} FROM (\n{found.sql}\n) AS listed\nWHERE {figure} {sign} 0",
    )


def _total(words, scope) -> Query | None:
    """ "How many units did Corvane sell?" and "how much did sunscreen grow in India?"."""
    words.take("how many|how much")
    words.take("category_s?")
    measure, change, amount = _measure(words)
    named = [*scope.brands, *scope.owners], [*scope.countries, *scope.regions]
    if not measure or words.rest() or any(len(names) > 1 for names in named):
        return None
    if not (any(named) or scope.category or scope.product):
        return None
    if scope.product:
        found = _source(scope, "product_name", measure, change, amount)
        return found
    # One name has one row, so the ranking of its kind holds the figure.
    for entity, chosen in (
        ("brand", scope.brands),
        ("owner", scope.owners),
        ("category", scope.category),
        ("country", scope.countries),
        ("region", scope.regions),
    ):
        if chosen:
            if measure == "market_share" and entity not in ("brand", "owner"):
                return None
            return _source(scope, entity, measure, change, amount)
    return None


def _review_count(words, scope, year) -> Query | None:
    """ "How many negative reviews mention the scent?"."""
    words.take("how many")
    bad = words.take("negative|bad|critical|poor|complaints|complain(?:s|ing)?(?: about)?")
    good = words.take("positive|good|happy|praise(?:s|d)?")
    themes = [name for name, said in THEMES.items() if words.take(said)]
    words.take("reviews|about|mention(?:s|ed|ing)?|get|gets|got|receive[sd]?|written|customers")
    words.take("category_s?")
    if words.rest() or (bad and good) or len(themes) != 1 or scope.owners:
        return None
    if scope.countries or scope.regions:
        return None
    column = "negative_reviews" if bad else "positive_reviews" if good else "reviews"
    where = [f"theme = '{themes[0]}'", *scope.where("brand", "category", "product_name")]
    note = ""
    if scope.month:
        where.append(f"month_start = '{scope.month}'")
    elif words.this_year:
        where.append(f"month_start >= '{year}-01-01'")
    else:
        note = "Of all reviews since the data starts, not only this year's."
    sql = f"SELECT sum({column}) AS {column}\nFROM mart_review_themes\nWHERE {' AND '.join(where)}"
    return Query("mart_review_themes", sql, note)


def _price_changes(words, scope, year) -> Query | None:
    """ "Which price rise cost the most units?" and "what was the largest price cut?"."""
    if scope.owners or scope.countries or scope.regions:
        return None
    said = PRICE_CHANGE.search(words.text)
    rise, cut = bool(said[2]), bool(said[3])
    words.text = PRICE_CHANGE.sub(" ", words.text)
    where = scope.where("brand", "category", "product_name")
    where += ["price_change > 0"] if rise else ["price_change < 0"] if cut else []
    if scope.month:
        last = date(scope.month.year + scope.month.month // 12, scope.month.month % 12 + 1, 1)
        where.append(f"change_date >= '{scope.month}' AND change_date < '{last}'")
    elif words.this_year:
        where.append(f"change_date >= '{year}-01-01'")
    words.take("category_s?")
    words.take(r"(?:in )?the (?:four|4) weeks|(?:in )?the 28 days|a month")
    table = "mart_price_impact"

    def sql(columns: str, more: Sequence[str] = (), rest: str = "") -> Query:
        every = [*where, *more]
        query = f"SELECT {columns}\nFROM {table}"
        return Query(table, query + (f"\nWHERE {' AND '.join(every)}" if every else "") + rest)

    # The end of a promotion blurs what a new price did to the sales, but not the price itself.
    clear = ["NOT follows_promotion"]
    if re.match(r"how many products?\b", words.text):
        words.take("how many|products?|get|gets|got|saw|went|through|with")
        return None if words.rest() else sql("count(DISTINCT product_name) AS products")
    if re.match(r"how many units\b", words.text):
        side = words.take("before|after")
        words.take("how many|units|sell|sold")
        if words.rest() or not side:
            return None
        return sql(f"sum(units_{side}) AS units_{side}", clear)
    if not re.match(r"(?:which|what|name)\b", words.text):
        return None
    words.take("products?|after|following|because of")
    limit = _number(words) or 1
    hurt = words.take("hurt|harmed|damaged|cost|reduced|lowered|lost|lose")
    helped = words.take("helped|raised|boosted|gained|lifted|increased")
    fell, rose = words.take(FELL), words.take(ROSE)
    units, revenue = words.take(MEASURES["units"]), words.take(MEASURES["revenue"])
    high, low = words.take(HIGH), words.take(LOW)
    if words.rest() - {"had"} or not high or low:
        return None
    down, up = bool(hurt or fell), bool(helped or rose)
    if not (units or revenue or down or up):
        if not (rise or cut):
            return None
        order = f"\nORDER BY price_change{' DESC' if rise else ''}, product_name LIMIT {limit}"
        return sql("product_name, price_change, change_date", rest=order)
    if down == up:
        return None
    figure = "revenue_change" if revenue and not units else "units_change"
    order = f"\nORDER BY {figure}{'' if down else ' DESC'}, product_name LIMIT {limit}"
    return sql(
        f"product_name, change_date, price_change, {figure}",
        [*clear, f"{figure} IS NOT NULL"],
        order,
    )
