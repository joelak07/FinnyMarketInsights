"""Decide how to answer a question, then answer it with a query, with reviews, or with both.

The small question model is only trusted to write a query and to sum up reviews. Everything else
is done in a way that is easier to predict: names are looked up in lists, and the kind of question
is taken from the example questions that mean nearly the same.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path

import yaml

from finny.assistant import measures, months, ollama, rankings, reviews, sql
from finny.assistant.months import RECENT, YEAR

STARS = {"negative": "low", "positive": "high", "any": "any"}
EXAMPLES_SHOWN = 4
SAYING = re.compile(r"\b(say|says|said|think|critics)\b", re.IGNORECASE)
OPINION_WORDS = {
    "negative": set(
        "dislike dislikes hate hates complain complains complaint complaints problem problems bad "
        "worst poor annoy annoys unhappy disappointed criticise critics criticism wrong irritation "
        "irritate leak leaks leaked broken nothing useless".split()
    ),
    "positive": set(
        "like likes love loves enjoy enjoys praise praises best recommend happy fans favourite "
        "appreciate great".split()
    ),
}

# How close a message must come to an example to count as a question about the market. The practice
# questions score 0.44 or more, and small talk 0.38 or less.
CLOSE_ENOUGH = 0.40
CAN_DO = (
    "I can answer questions about the brands, countries, products, prices, market share and "
    'reviews in this market. For example: "Which brand is growing the fastest?" or '
    '"What do people dislike about Corvane shampoo?"'
)
SMALL_TALK = {
    r"(hel+o+w*|hal+o+|hi+|hey+|yo|good (morning|afternoon|evening))( there| again)?( finny)?": (
        f"Hello! I'm Finny. {CAN_DO}"
    ),
    r"(many )?(thanks|thank you|thx|cheers)( a lot| so much| very much)?( finny)?": (
        "You're welcome! Ask me anything else about the market."
    ),
    r"((good)?bye|see you( later)?|good night)( finny)?": "Goodbye!",
    r"(who|what) (are you|is finny)|whats your name": f"I'm Finny, your market assistant. {CAN_DO}",
    r"help( me)?|how (can|do) (you help( me)?|i use (you|this))": CAN_DO,
    r"what (can|could|should|do) (you|i) (do|ask|answer|know|help)( you| me)?( (about|with))?": (
        CAN_DO
    ),
    # "What type of questions can you answer" and "what are the questions I can ask you"
    r"(what|which)( are)?( the)?( (type|kind|sort)s?( of)?)? (questions?|things|topics) "
    r"((can|could|should|do) (you|i)|(you|i) (can|could|should)) "
    r"(ask|answer|do|know)( you)?( about)?": (CAN_DO),
}

# "What about others?", "and the rest" or "show more", after an answer.
MORE = re.compile(
    r"((and|ok|so) )?((what|how) about |show( me)? |list |which |any |what are )?(all )?(the )?"
    r"(others?|other (ones|brands|products|companies|categories|countries|regions)|rest|more"
    r"|next( ones?)?)|(and )?(who|what|which) else|whats next"
)
MORE_ROWS = 10
COMPARED_ROWS = 20  # As many as the page shows without scrolling.
# "Compare it with the others" or "how does Corvane compare to its rivals".
AGAINST_OTHERS = re.compile(
    r"\W*(?:(?:and|so|ok|now|please|can you) )*(?:compare|how (?:does|do|is|are)) (?P<what>.*?)\s*"
    r"(?:compared? |doing )?(?:with|to|against|vs|versus) (?:all )?(?:of )?(?:the |its |their )?"
    r"(?:others?|rest|rivals|competitors|competition"
    r"|other (?:ones|brands|products|countries|regions))(?: of them)?\W*",
    re.IGNORECASE,
)
# The tables with one row for each name, so that a figure of one can be shown for all the others.
ONE_ROW_EACH = {
    "mart_brand_scorecard": "brand",
    "mart_country_scorecard": "country",
    "mart_region_scorecard": "region",
}
# "How is it in India" has only these words and a name, so it has no question of its own.
FILLER = set(
    "how what about is was are were does do did it that they them this the and but in for of look "
    "looking doing going there then same show me tell so ok only just s".split()
)
WORLDWIDE = re.compile(
    r",?\s*\b(globally|worldwide|(in|across) the (whole )?world|overall)\b", re.I
)
COMPARE = re.compile(r"\b(compare[ds]?|comparison|versus|vs|against|difference between)\b", re.I)
# What a comparison shows, side by side.
COMPARED = {
    "brand": "revenue, revenue_growth, market_share, share_change_points, rating, return_rate",
    "country": "revenue, revenue_growth, units, rating, return_rate, top_brand",
    "region": "revenue, revenue_growth, units, rating, return_rate, top_brand",
}
# What a comparison with last year shows. The tables hold more about last year for brands.
YEARS_COMPARED = {
    "brand": "revenue_last_year, revenue, revenue_growth, rating_last_year, rating, "
    "return_rate_last_year, return_rate",
    "country": "revenue_last_year, revenue, revenue_growth, units_growth",
    "region": "revenue_last_year, revenue, revenue_growth, units_growth",
}
# "Which is performing best?" and "which one has the lowest rating?", after a list.
OF_THE_LIST = re.compile(r"^\W*(?:(?:and|so|ok)\s+)?(?:which|what|who)\b", re.IGNORECASE)
HIGHEST = set("best most highest top biggest largest strongest fastest greatest".split())
LOWEST = set("worst least lowest smallest weakest slowest poorest".split())
GROWING = set(
    "perform performs performing performed doing growing grows grew fastest slowest".split()
)
SELLING = set("sell sells selling sold".split())
NAME_COLUMNS = {
    "product_name": "products",
    "brand": "brands",
    "country": "countries",
    "region": "regions",
    "category": "categories",
}
# "What shampoos do we have?" and "list our products"
OUR_LIST = re.compile(
    r"\W*(?:what|which|list|show)(?: me)?(?: are)?(?: all)?(?: of)?(?P<our> our| my)?"
    r" (?P<what>[\w ]+?)(?P<have> (?:do|are) we (?:have|sell|selling|make|own|offer))?\W*",
    re.IGNORECASE,
)
THEY = re.compile(r"\b(they|them|their|these|those)\b", re.IGNORECASE)
# Not "us", which is more often the United States.
OUR = re.compile(r"\b(we|our|my)\b", re.IGNORECASE)
WE_SOLD = re.compile(
    r"\bhow (?:much|many (units)) (?:did|do|have) we (?:sell|sold|earn|earned|make|made)\b",
    re.IGNORECASE,
)
# Any other word, such as "rating", asks for a figure of its own, which the model looks up.
YEAR_WORDS = set(
    "compare compared comparison versus vs against difference between how does do did is it s the "
    "this last previous prior year before with to and performance sales in for of".split()
)
# With one of these, the question is about sales in those months, which are looked up without the
# model: it gets their dates wrong.
CHANGED = re.compile(
    r"\b(compare[ds]?|comparison|versus|vs|against|prior|before|preceding|earlier|perform\w*"
    r"|sell|sells|selling|sold|sales|units|revenue|bad|badly|worst|poorly|well|best|top"
    r"|doing|grow\w*|grew|chang\w*|trend\w*|develop\w*|declin\w*|fell|dropp?\w*)\b",
    re.IGNORECASE,
)
BY_SIZE = re.compile(r"\b(sell|sells|selling|sold|sales|units|revenue|best|top)\b", re.IGNORECASE)
OVER_TIME = re.compile(
    r"\b(compare[ds]?|versus|vs|against|before|prior|grow\w*|grew|chang\w*|trend\w*|perform\w*)\b",
    re.IGNORECASE,
)
WORST_FIRST = re.compile(
    r"\b(bad|badly|worst|poorly|declin\w*|fell|dropp?\w*|lost|losing|shr[aiu]nk\w*|slowest)\b", re.I
)
ONLY_BRANDS_BY_MONTH = (
    "By month, I only have the revenue, units and market share of brands and categories. For "
    'example: "How did the brands do in the last 3 months compared with the 3 months before?"'
)
# Around the names and figures, these add nothing: "with respect to its market share, please".
AROUND = FILLER | set(
    "with respect terms regarding about based on give please can could you i see want know also "
    "too s its their of each all every brand brands performance perform performed performing "
    "well far now current currently year overall whole numbers figures to as per much many "
    "has have had been kpi kpis metrics".split()
)
# With one of these, a message is a question of its own and not about the one before.
OWN_QUESTION = re.compile(
    r"\b(which|who|brands?|products?|compan\w+|categor\w+|countr\w+|regions?|total|market|world"
    r"|reviews?|customers?|people|buyers|prices?|highest|lowest|most|least|best|worst|top)\b",
    re.IGNORECASE,
)
ABOUT_THE_MARKET = re.compile(
    r"\b(brand|product|compan|categor|countr|region|world|market|price|review|theme|subject|launch"
    r"|sold|sell|unit|revenue|sales|total|cheap|expensive|owner|return|rating|share)",
    re.IGNORECASE,
)
# "Which brands are losing market share?" asks for those that fell, and not for all of them.
LISTED = re.compile(
    r"^\W*(?:which|what|list|show|name)\s+(?:me\s+)?(?:are\s+)?(?:all\s+)?(?:the\s+)?"
    r"(brand|countr|region|categor)(?:s|y|ies)?\b",
    re.IGNORECASE,
)
FELL = re.compile(
    r"\b(los(?:e|es|ing|t)|declin(?:e|ed|ing)|fell|fall(?:s|ing|en)?|shr[aiu]nk(?:s|ing)?"
    r"|dropp(?:ed|ing)|decreas(?:ed|ing)|down)\b",
    re.IGNORECASE,
)
ROSE = re.compile(
    r"\b(gain(?:s|ed|ing)?|grew|grow(?:s|ing|n)?|r(?:ose|ising|isen)|increas(?:ed|ing)|up)\b",
    re.IGNORECASE,
)
THAN_LAST_YEAR = re.compile(
    r"\b(?:(?:compared|relative) (?:to|with)|than|versus|vs|against|since|from) last year\b", re.I
)
UNCLEAR = (
    "I'm not sure what this is about. Name a brand, product, category or country, such as "
    '"How is Corvane doing in India?"'
)
OF_WHAT = (
    "The {0} of what? Name a brand, category or country, such as "
    '"What is the {0} of Corvane in India?"'
)
NOT_BOTH = (
    "I'm not sure what to compare. Name two brands, two countries or two regions, such as "
    '"Compare Canada and India", or one and a year, such as "Compare Canada with last year".'
)
NO_OTHERS = (
    "I'm not sure what to compare with the others. Name a brand, product, country or region, such "
    'as "Compare Corvane with the others".'
)
NO_LIST = (
    "The last answer wasn't part of a list, so I don't know which others you mean. Name one, such "
    'as "What about Tindrel?", or ask for a list, such as "Which brands are growing?"'
)

CAN_COMPARE = "I can compare brands, companies, categories, products, countries and regions."
# Things the answer tables don't hold. Without this list, the model picks another column and gives
# an answer that looks right, such as the biggest brand owner when asked for the biggest retailer.
NOT_IN_THE_DATA = {
    r"cit(y|ies)|states?|provinces?|midwest|northeast": (
        f"The reports go down to countries, not to states or cities. {CAN_COMPARE}"
    ),
    r"retailers?|stores?|shops?|supermarkets?": (
        f"The reports don't compare retailers or stores. {CAN_COMPARE}"
    ),
    r"profits?|profitable|margins?": (
        "The data has revenue but no costs, so I can't work out profit. "
        "I can tell you about revenue, units and prices."
    ),
    r"age|ages|gender|men|women|teenagers|income|demographics?": (
        "The data doesn't say who the buyers are. I can tell you what they buy and what they "
        "write in reviews."
    ),
    r"forecasts?|predict(ion|ions)?|next (week|month|quarter|year)|in the future": (
        "I can't predict the future. I can tell you how this year compares with last year."
    ),
}

# Other names for a place. Capitals matter only for "US", because "us" is also a word.
PLACE_NAMES = {
    r"\bU\.?S\.?(A\b\.?|\b)|(?i:\b(the )?united states( of america)?\b)": "United States",
    r"(?i:\b(the )?(uk|u\.k\.|united kingdom|great britain|britain)\b)": "United Kingdom",
    r"(?i:\b(the )?(uae|emirates|united arab emirates)\b)": "United Arab Emirates",
    r"(?i:\b(the )?korea\b)(?<!South Korea)(?<!south korea)": "South Korea",
    r"(?i:\bnorth(ern)? europe\b)": "North Europe",
    r"(?i:\bwest(ern)? europe\b)": "West Europe",
    r"(?i:\bsouth(ern)? europe\b)": "South Europe",
    r"(?i:\b(the )?(asia[- ]pacific|apac)\b)": "Asia Pacific",
    r"(?i:\b(the )?(middle east (and|&) africa|mea)\b)": "Middle East and Africa",
}
WISE = re.compile(r"\b(brand|country|region|category|product)[- ]?wise\b", re.IGNORECASE)
# "By country", "per region", "across all countries" or "in each category".
BREAKDOWN = re.compile(
    r"\b(?:by|per|across|(?:in|for|from) (?:each|every|all|different|various)|each|every)\s+"
    r"(?:(?:the|its|all|different|various)\s+)*(brand|countr|region|categor)(?:s|y|ies)?\b",
    re.IGNORECASE,
)
PLACE_TABLES = {"mart_country_scorecard", "mart_region_scorecard", "mart_country_brands"}
ABOUT_PLACES = re.compile(r"\b(countr(y|ies)|regions?|parts? of the world)\b", re.IGNORECASE)
NOT_BY_PLACE = re.compile(
    r"\b(products?|price (change|rise|cut|increase)s?|launch(es|ed)?|months?|monthly)\b", re.I
)
NO_SUCH_SPLIT = (
    "I can't split products or price changes by country or region. For a place, I can tell you "
    "about its brands, categories, revenue, growth, ratings and reviews, and compare two months."
)

SUMMARY = """Answer the question from the numbered reviews, in one to three short statements.
Give the reasons, such as what broke or what felt good, not only a verdict.
Give the numbers of the reviews that say so. Use the reviews' own words, and no figures."""
SUMMARY_EXAMPLE = (
    "Question: What do people think of the lid?\n\nReviews:\n"
    "[1] The lid is hard to open.\n[2] Arrived late.\n[3] I can't open the lid with wet hands.",
    {"statements": [{"text": "The lid is hard to open", "reviews": [1, 3]}]},
)
_COMMON = set(
    "the and for this that with was were are not but they them their its it's has have had very "
    "customers customer people buyers reviews review product products say says said about from "
    "like dislike find found complain brand new favourite won't buy again expected better".split()
)


@dataclass(frozen=True)
class Example:
    question: str
    source: str  # figures or reviews
    kind: str  # The table for figures, or the opinion for reviews.
    query: str = ""


@dataclass(frozen=True)
class Part:
    """A question, or half of one, and how it was understood."""

    text: str
    source: str
    kind: str
    ranked: list[tuple[float, Example]] = field(repr=False)


@dataclass
class Names:
    """What a question can mention. Read from the answer tables, so it follows the data."""

    brands: list[str]
    categories: list[str]
    products: dict[str, tuple[str, str, str]] = field(default_factory=dict)
    places: dict[str, str] = field(default_factory=dict)  # Name: country or region
    owners: list[str] = field(default_factory=list)


@dataclass
class Reply:
    question: str
    figures: sql.Answer | None = None
    filter: reviews.Filter | None = None
    found: reviews.Found | None = None
    summary: str = ""
    note: str = ""  # What the figures cover, when the question left that open.
    message: str = ""  # Instead of an answer, when it wasn't a question about the market.
    parts: list[Part] = field(default_factory=list)
    listed: Reply | None = None  # The list that this one was picked from.


def load() -> tuple[Names, dict[str, str], date]:
    with sql.connect() as db:

        def column(query: str) -> list:
            return [row[0] for row in db.execute(query)]

        names = Names(
            column("SELECT brand FROM marts.mart_brand_scorecard ORDER BY brand"),
            column("SELECT DISTINCT category FROM marts.mart_brand_share ORDER BY category"),
        )
        rows = db.execute(
            "SELECT product_name, product_id, brand, category FROM marts.mart_product_yoy"
        )
        names.products = {name: (code, brand, category) for name, code, brand, category in rows}
        names.places = dict.fromkeys(
            column("SELECT country FROM marts.mart_country_scorecard ORDER BY country"), "country"
        ) | dict.fromkeys(
            column("SELECT region FROM marts.mart_region_scorecard ORDER BY region"), "region"
        )
        names.owners = column("SELECT DISTINCT owner FROM marts.mart_brand_scorecard")
        today = column("SELECT max(report_date) FROM marts.mart_product_yoy")[0]
        return names, sql.tables(db), today


@lru_cache
def examples() -> list[Example]:
    text = Path(__file__).with_name("examples.yml").read_text("utf-8")
    listed = yaml.safe_load(text)
    found = [
        Example(entry["ask"], "figures", table, entry["sql"])
        for table, entries in listed["figures"].items()
        for entry in entries
    ]
    found += [
        Example(question, "reviews", opinion)
        for opinion, questions in listed["reviews"].items()
        for question in questions
    ]
    return found


def mentioned(text: str, names: Names) -> reviews.Filter:
    """Find the product, brand, category and place by name."""
    places = {names.places[p]: p for p in _places(text, names)}
    text = text.lower()
    for name, (code, brand, category) in names.products.items():
        if name.lower() in text:
            return reviews.Filter(brand, category, code, **places)
    brand = next((b for b in names.brands if b.lower() in text), None)
    category = next(
        (c for c in names.categories if re.search(rf"\b{re.escape(c.lower())}(s|es)?\b", text)),
        None,
    )
    return reviews.Filter(brand, category, **places)


def _places(text: str, names: Names) -> list[str]:
    return [p for p in names.places if re.search(rf"\b{re.escape(p)}\b", text, re.IGNORECASE)]


def with_full_places(text: str) -> str:
    """Write "the UK" or "northern Europe" the way the tables do."""
    for other, name in PLACE_NAMES.items():
        text = re.sub(other, name, text)
    return WISE.sub(r"by \1", text)


def masked(text: str, names: Names) -> str:
    """Take the names out, so that a question is compared by its meaning and not its brand."""
    for name in sorted(names.products, key=len, reverse=True):
        text = re.sub(re.escape(name), "the product", text, flags=re.IGNORECASE)
    for brand in names.brands:
        text = re.sub(re.escape(brand), "the brand", text, flags=re.IGNORECASE)
    for category in names.categories:
        text = re.sub(re.escape(category), "category", text, flags=re.IGNORECASE)
    for place, sort in names.places.items():
        text = re.sub(rf"\b{re.escape(place)}\b", f"the {sort}", text, flags=re.IGNORECASE)
    return text


def nearest(text: str, names: Names) -> list[tuple[float, Example]]:
    """All examples with how close they are, the closest first."""
    known = _example_vectors(tuple(masked(e.question, names) for e in examples()))
    vector = ollama.embed([masked(text, names)])[0]
    scores = [sum(a * b for a, b in zip(vector, other, strict=True)) for other in known]
    return sorted(zip(scores, examples(), strict=True), key=lambda pair: -pair[0])


@lru_cache
def _example_vectors(questions: tuple[str, ...]) -> list[list[float]]:
    return ollama.embed(list(questions))


def kind(
    ranked: list[tuple[float, Example]],
    source: str | None = None,
    tables: set[str] | None = None,
) -> tuple[str, str]:
    """The kind most of the three closest examples have, counting closer ones more."""
    votes: dict[tuple[str, str], float] = defaultdict(float)
    chosen = [
        (score, e)
        for score, e in ranked
        if source in (None, e.source) and (tables is None or e.kind in tables)
    ][:3]
    for score, example in chosen:
        votes[example.source, example.kind] += max(score, 0) ** 2
    return max(votes, key=votes.get)


def parts(question: str) -> list[str]:
    """Split "What is its share, and what do people say?" into its two questions."""
    words = "what|which|why|how|who|do|does|did|is|are|show"
    found = re.split(rf",?\s+and\s+(?=(?:{words})\b)", question.strip(), flags=re.IGNORECASE)
    return [part.strip(" ?.") + "?" for part in found if part.strip(" ?.")]


def _with_names(question: str, names: Names) -> str:
    """Give the model the exact values to filter on."""
    about = mentioned(question, names)
    if about.product_id:
        name = next(n for n, (code, *_) in names.products.items() if code == about.product_id)
        found = [f"product_name = '{name}'"]
    else:
        found = [f"brand = '{about.brand}'"] if about.brand else []
        found += [f"category = '{about.category}'"] if about.category else []
        found += [f"{names.places[p]} = '{p}'" for p in _places(question, names)]
    return f"{question}\nNamed in the question: {', '.join(found) or 'no brand, category or place'}"


def _figures(question, ranked, table, names, known, today) -> sql.Answer:
    # The closest example comes last, next to the question.
    close = [e for _, e in ranked if e.kind == table][:EXAMPLES_SHOWN][::-1]
    shown = [(_with_names(e.question, names), e.query) for e in close]
    known_names = [*names.brands, *names.places]
    not_named = [name for name in known_names if name.lower() not in question.lower()]
    about = mentioned(question, names)
    # A product's name already says its brand and category.
    named = [] if about.product_id else [about.brand, about.category]
    named = [name for name in (*named, *_places(question, names)) if name]
    text = _with_names(question, names)
    if asked := RECENT.search(question):
        # The model can't count back from today, and Postgres only knows the PC's clock.
        count, end, _ = months.window(asked, today)
        start, stop = months.first_day(end - count), months.first_day(end) - timedelta(days=1)
        text += f"\nThe dates to filter on: BETWEEN '{start}' AND '{stop}'"
        named.append(f"{start}")
    elif len(month := months.named(question, today)) == 1 and re.search(r"\b20\d\d\b", question):
        named.append(f"{months.first_day(month[0])}")
    return sql.ask(text, known[table], today, shown, not_named, named)


def _from_figures(figures: sql.Answer | None, names: Names) -> reviews.Filter:
    """For "Which brand lost most, and what do critics say?", take the brand from the first row."""
    if figures and figures.rows:
        for value in figures.rows[0]:
            found = mentioned(str(value), names)
            if found.brand:
                return found
    return reviews.Filter()


def summarise(question: str, found: list[dict]) -> str:
    listed = "\n".join(f"[{n}] {review['review_text']}" for n, review in enumerate(found, 1))
    statement = {
        "type": "object",
        "properties": {
            "text": {"type": "string"},
            "reviews": {
                "type": "array",
                "items": {"enum": list(range(1, len(found) + 1))},
                "minItems": 1,
            },
        },
        "required": ["text", "reviews"],
    }
    schema = {
        "type": "object",
        "properties": {
            "statements": {"type": "array", "items": statement, "minItems": 3, "maxItems": 3}
        },
        "required": ["statements"],
    }
    reply = ollama.chat(
        [
            {"role": "system", "content": SUMMARY},
            {"role": "user", "content": SUMMARY_EXAMPLE[0]},
            {"role": "assistant", "content": json.dumps(SUMMARY_EXAMPLE[1])},
            {"role": "user", "content": f"Question: {question}\n\nReviews:\n{listed}"},
        ],
        schema,
    )
    try:
        statements = json.loads(reply)["statements"]
    except (ValueError, KeyError):
        return ""  # Cut off before the end. The reviews are shown anyway.
    return checked(statements, [review["review_text"] for review in found])


def checked(statements: list[dict], texts: list[str]) -> str:
    """Keep a statement only with the reviews that share words with it: two, if it has several."""

    def words(text: str) -> set[str]:
        return {word for word in re.findall(r"[a-z']{3,}", text.lower())} - _COMMON

    kept = []
    for statement in statements:
        text = statement["text"].strip().rstrip(".")
        cited = [
            n
            for n in sorted(set(statement["reviews"]))
            if 1 <= n <= len(texts)
            and len(words(text) & words(texts[n - 1])) >= (2 if len(words(text)) > 3 else 1)
        ]
        # One telling word, as in "Not great", is a verdict without a reason.
        if len(words(text)) > 1 and cited:
            kept.append(f"{text} {''.join(f'[{n}]' for n in cited)}.")
    return " ".join(kept)


def opinion(text: str, otherwise: str) -> str:
    """Words like "complain" and "love" say it more clearly than a similar example does."""
    words = set(re.findall(r"[a-z]+", text.lower()))
    found = {name for name, listed in OPINION_WORDS.items() if words & listed}
    return found.pop() if len(found) == 1 else otherwise


def understand(question: str, names: Names) -> list[Part]:
    """Sort the question into figures and reviews. Only split it if its parts differ in that."""

    def part(text: str) -> Part:
        ranked = nearest(text, names)
        source, sort = kind(ranked)
        if source == "figures" and SAYING.search(text):
            source, sort = kind(ranked, "reviews")
        if source == "figures":
            # Only these tables know places, and the others would answer for the whole world.
            local = bool(ABOUT_PLACES.search(text) or _places(text, names))
            every = {e.kind for _, e in ranked if e.source == "figures"}
            tables = PLACE_TABLES if local else every - PLACE_TABLES
            if mentioned(text, names).category:
                tables = tables - set(ONE_ROW_EACH)  # These don't know categories.
            _, sort = kind(ranked, "figures", tables)
        return Part(text, source, opinion(text, sort) if source == "reviews" else sort, ranked)

    found = [part(text) for text in parts(question)]
    if len({p.source for p in found}) == 1:
        return [part(question)]
    # One of each is enough, and the figures come first because they can name a brand.
    first = {p.source: p for p in reversed(found)}
    return [first[source] for source in sorted(first)]


def _without_names(text: str, names: Names) -> set[str]:
    """The words that are left when brands, categories and places are taken out."""
    for name in (*names.brands, *names.categories, *names.places):
        text = re.sub(rf"\b{re.escape(name)}(s|es)?\b", " ", text, flags=re.IGNORECASE)
    return set(re.findall(r"[a-z]+", text.lower()))


def with_subject(question: str, earlier: Reply | None, names: Names) -> str:
    """Put a name in the place of "it", so that "its rating" becomes "Corvane's rating"."""
    pronoun = r"\b(its|their|it|they|them)\b"
    if not earlier or not re.search(pronoun, question, re.IGNORECASE):
        return question
    before = _named(with_full_places(earlier.question), names)
    if not before.get("brand") and earlier.figures and len(earlier.figures.rows) == 1:
        # After "Which brand is the biggest in Germany?", "it" is the brand and not Germany.
        before = _named(" ".join(map(str, earlier.figures.rows[0])), names) or before
    now = _named(with_full_places(question), names)
    if earlier.figures and len(earlier.figures.rows) == 1 and not now:
        row = _subject(" ".join(map(str, earlier.figures.rows[0])), names)
        before = {"brand": [row.product]} if row.product else before
    sort = next((kind for kind in ("brand", "country", "region") if before.get(kind)), None)
    # A brand can be asked about in a new place, but one place can't be inside another.
    if not sort or len(before[sort]) != 1 or now.get(sort) or (now and sort != "brand"):
        return question
    [name] = before[sort]
    return re.sub(
        pronoun,
        lambda said: f"{name}'s" if said[0].lower() in ("its", "their") else name,
        question,
        flags=re.IGNORECASE,
    )


def follow_up(question: str, earlier: str | None, names: Names) -> str:
    """Complete "What about Tindrel?" with the question before it, and the new name in it."""
    short = re.match(r"(and|what about|how about|and what about)\b", question.strip(), re.I)
    question, earlier = with_full_places(question), earlier and with_full_places(earlier)
    new, old = mentioned(question, names), mentioned(earlier or "", names)
    if not earlier or len(question.split()) > 9:
        return question
    left = _without_names(WORLDWIDE.sub("", question), names)
    if WORLDWIDE.search(question) and not left - FILLER:
        return _worldwide(earlier, names)
    if recent := RECENT.search(question):
        left = _without_names(RECENT.sub("", question), names)
        if not left - FILLER - YEAR_WORDS and not _named(question, names) and not new.category:
            size = f"{recent[1] or recent[3] or ''} {recent[2] or recent[4]}".strip()
            asked = f"in the last {size}"
            if RECENT.search(earlier):
                return earlier if CHANGED.search(earlier) else question
            return f"{earlier.rstrip(' ?.')} {asked}?"
    if not short and _without_names(question, names) - FILLER:
        return question
    # "How is Tindrel doing" is a whole question, and "how is it doing in Germany" isn't.
    whole = re.search(r"\b(do|does|did|doing|look|looking)\b", question, re.IGNORECASE)
    points_back = re.search(r"\b(it|that|they|them|this|there|same)\b", question, re.IGNORECASE)
    if not short and whole and not points_back:
        return question
    earlier = WORLDWIDE.sub("", earlier) if new.country or new.region else earlier
    if short and re.fullmatch(
        rf"{short[0]} (in |for )?({YEAR.pattern})\W*", question.strip(), re.I
    ):
        return _other_year(question, earlier) or question
    text, changed = earlier, False
    for now, before in (
        (new.brand, old.brand),
        (new.category, old.category),
        (new.country or new.region, old.country or old.region),
    ):
        if now and before:
            text = re.sub(re.escape(before), now, text, flags=re.IGNORECASE)
            changed = True
    # "What about Germany?" can also narrow a question that named no place. Not one with two halves,
    # because only the second would get the place, and not "Which country", which asks for one.
    if len(parts(earlier)) == 1:
        for now, before, asked_for in (
            (new.category, old.category, r"\bcategor(y|ies)\b"),
            (new.country or new.region, old.country or old.region, ABOUT_PLACES),
        ):
            if now and not before and not re.search(asked_for, earlier):
                text, changed = f"{text.rstrip(' ?.')} in {now}?", True
    return text if changed else question


def _named(text: str, names: Names) -> dict[str, list[str]]:
    """Every brand, country and region in the text, by kind and in the order they appear."""
    found: dict[str, list[str]] = defaultdict(list)
    kinds = dict.fromkeys(names.brands, "brand") | names.places
    places = {n: re.search(rf"\b{re.escape(n)}\b", text, re.IGNORECASE) for n in kinds}
    for name in sorted((n for n in kinds if places[n]), key=lambda n: places[n].start()):
        found[kinds[name]].append(name)
    return found


def compared(question: str, earlier: Reply | None, names: Names) -> str | None:
    """Complete "Compare it with India" with what the question or answer before was about."""
    question = with_full_places(question)
    new = _named(question, names)
    if not (earlier and COMPARE.search(question)):
        return None
    if YEAR.search(question) and not new and not mentioned(question, names).category:
        return _compared_years(question, earlier, names)
    if sum(map(len, new.values())) != 1:
        return None
    [(sort, [other])] = new.items()
    before = with_full_places(earlier.question)
    old = _named(before, names)
    if mentioned(before, names).category or set(old) - {sort}:
        # A comparison is of whole brands or places. Ask the same of the other one instead.
        text = f"What about {other}?"
        same = follow_up(text, before, names)
        return None if same == text else same
    known = old.get(sort)
    if not known and earlier.figures and len(earlier.figures.rows) == 1:
        known = _named(" ".join(map(str, earlier.figures.rows[0])), names).get(sort)
    known = [name for name in known or [] if name != other]
    return f"Compare {' and '.join([*known, other])}" if known else None


def _compared_years(question: str, earlier: Reply, names: Names) -> str | None:
    """Complete "Compare it with this year" with what the question or answer before was about."""
    if set(re.findall(r"[a-z]+", question.lower())) - YEAR_WORDS - {"that", "them"}:
        return None
    before = with_full_places(earlier.question)
    named = _named(before, names)
    if not named and earlier.figures and len(earlier.figures.rows) == 1:
        named = _named(" ".join(map(str, earlier.figures.rows[0])), names)
    if len(named) == 1 and earlier.figures and not mentioned(before, names).category:
        [chosen] = named.values()
        return f"Compare {' and '.join(chosen)} this year with last year"
    return _other_year(question, before)


def _other_year(question: str, earlier: str) -> str | None:
    """The question before, about the year that is asked for now."""
    year = "this year" if re.search(r"\bthis year\b", question, re.IGNORECASE) else "last year"
    if len(parts(earlier)) > 1:
        return None
    if YEAR.search(earlier):
        return YEAR.sub(year, earlier)
    return f"{earlier.rstrip(' ?.')} {year}?"


def _with_last_year(question: str, names: Names) -> sql.Answer | None:
    """Brands, countries or regions this year and last year. None if it asks for something else."""
    named = _named(question, names)
    left = question
    for name in (name for chosen in named.values() for name in chosen):
        left = re.sub(rf"\b{re.escape(name)}\b", " ", left, flags=re.IGNORECASE)
    if len(named) != 1 or set(re.findall(r"[a-z]+", left.lower())) - YEAR_WORDS:
        return None
    [(sort, chosen)] = named.items()
    return _side_by_side(sort, chosen, YEARS_COMPARED[sort])


def _comparison(question: str, names: Names) -> sql.Answer | None:
    """Two or more brands, countries or regions side by side. None if it asks for something else."""
    named = _named(question, names)
    words = set(re.findall(r"[a-z]+", question.lower()))
    about_reviews = SAYING.search(question) or words & set().union(*OPINION_WORDS.values())
    if not COMPARE.search(question):
        return None
    if YEAR.search(question):
        return _with_last_year(question, names)
    if len(named) != 1 or about_reviews:
        return None
    [(sort, chosen)] = named.items()
    if len(chosen) < 2 or mentioned(question, names).category or NOT_BY_PLACE.search(question):
        return None
    return _side_by_side(sort, chosen, COMPARED[sort])


def _side_by_side(sort: str, chosen: list[str], figures: str) -> sql.Answer:
    table = next(table for table, column in ONE_ROW_EACH.items() if column == sort)
    listed = ", ".join("'" + name.replace("'", "''") + "'" for name in chosen)
    return sql.run(
        f"SELECT {sort}, {figures} FROM {table} WHERE {sort} IN ({listed}) ORDER BY revenue DESC"
    )


def _worldwide(question: str, names: Names) -> str:
    """The question without its place, for "and globally?"."""
    for place in _places(question, names):
        question = re.sub(rf"\s*\b(in|for) {re.escape(place)}\b", "", question, flags=re.I)
    return question


def _months(question: str, names: Names, today: date) -> Reply | None:
    """How brands, categories or places did in some months, against the months before those."""
    named = months.named(question, today)
    if not named and not RECENT.search(question):
        return None
    words = set(re.findall(r"[a-z]+", question.lower()))
    # The model has tables of its own for reviews and price changes, and those have dates.
    elsewhere = {"review", "reviews", "complain", "complaints", "price", "prices", "launched"}
    if SAYING.search(question) or words & elsewhere:
        return None
    places = _named(question, names)
    brands = places.pop("brand", [])
    local = bool(places or ABOUT_PLACES.search(question))
    # The model can look up one month of the whole market itself.
    changed = OVER_TIME if named else CHANGED
    if not (local or len(named) > 1 or changed.search(question)):
        if named or "share" not in words:
            return None
    about = mentioned(question, names)
    other = r"\b(products?|compan(y|ies)|owners?|ratings?|returns?|return rates?)\b"
    if about.product_id or re.search(other, question, re.IGNORECASE):
        return Reply(question, message=ONLY_BRANDS_BY_MONTH)

    table = "mart_country_months" if local else "mart_brand_share"
    first = sql.run(f"SELECT min(period_start) FROM {table}")
    if first.error or not first.rows:
        return Reply(question, figures=first)
    try:
        asked = months.understand(question, today, first.rows[0][0])
    except months.NotPossible as reason:
        return Reply(question, message=str(reason))

    chosen = {"brand": brands, "category": [about.category] if about.category else [], **places}
    place = _place_column(question, places)
    if "share" in words:
        now, before = (months.total("revenue", part) for part in (asked.now, asked.before))
        more = []
        if words & {"revenue", "sales", "growth"}:
            more.append("revenue")
        if "units" in words:
            more.append("units")
        units = tuple(months.total("units", part) for part in (asked.now, asked.before))
        query = months.share_query(table, place, now, before, chosen, more, units)
        query += _share_order(question)
    else:
        by_category = re.search(r"\bcategor(y|ies)\b", question, re.IGNORECASE)
        sort = place or ("category" if by_category else "brand")
        if sort == "brand" and not brands and not words & {"brand", "brands"}:
            sort = "category" if about.category else ""
        if brands or sort == "brand":
            # With the market share, because "how did it perform" asks for everything.
            totals = [
                tuple(months.total(figure, part) for part in (asked.now, asked.before))
                for figure in ("revenue", "units")
            ]
            query = months.share_query(
                table, place, *totals[0], chosen, ["revenue", "units"], totals[1], share_last=True
            )
        else:
            query = months.sales_query(table, [sort] if sort else [], asked, chosen)
        if sort:
            # "Which brand sold best" is about size, "how did the brands do" is about change.
            size = BY_SIZE.search(question) and not OVER_TIME.search(question)
            by = "units" if "units" in words else "revenue"
            worst = WORST_FIRST.search(question)
            by += "" if size and not worst else "_change"
            query += f"ORDER BY {by} {'ASC' if worst else 'DESC'} NULLS LAST"
    fell, rose = FELL.search(question), ROSE.search(question)
    if LISTED.search(question) and bool(fell) != bool(rose) and not words & {"most", "least"}:
        # "Which brands lost share last month" asks for those that did, and not for all of them.
        change = "revenue_change"
        if "share" in words:
            change = "share_change_points"
        elif "units" in words:
            change = "units_change"
        query = (
            f"SELECT * FROM (\n{query}\n) AS listed\nWHERE {change} {'<' if fell else '>'} 0\n"
            f"ORDER BY {change}{'' if fell else ' DESC'}"
        )
    figures = sql.run(query)
    part = Part(question, "figures", table, [])
    return Reply(question, figures=figures, note=asked.note, parts=[part])


def _place_column(question: str, places: dict[str, list[str]]) -> str:
    """The kind of place to list, if the question is about more than one."""
    for column, words in (("country", r"\bcountr(y|ies)\b"), ("region", r"\bregions?\b")):
        if len(places.get(column, [])) > 1 or re.search(words, question, re.IGNORECASE):
            return column
    return ""


def _share_order(question: str) -> str:
    if WORST_FIRST.search(question):
        return "ORDER BY share_change_points"
    return "ORDER BY market_share DESC"


def _share_in_a_place(question: str, names: Names) -> Reply | None:
    """A brand's share of everything sold in a country. The table only has it by category."""
    places = _named(question, names)
    brands = places.pop("brand", [])
    share = re.search(r"\bshares?\b", question, re.IGNORECASE)
    if not share or not places or mentioned(question, names).category or len(parts(question)) > 1:
        return None
    if SAYING.search(question) or not (brands or re.search(r"\bbrands?\b", question, re.I)):
        return None
    query = months.share_query(
        "mart_country_brands",
        _place_column(question, places),
        "sum(revenue)",
        "sum(revenue_last_year)",
        {"brand": brands, **places},
    )
    return Reply(
        question,
        figures=sql.run(query + _share_order(question)),
        note="This year so far, compared with the same dates last year.",
        parts=[Part(question, "figures", "mart_country_brands", [])],
    )


def _subject(text: str, names: Names) -> measures.Subject:
    """The brands, places, category or product that a text names."""
    about = mentioned(text, names)
    if about.product_id:
        product = next(n for n, (code, *_) in names.products.items() if code == about.product_id)
        return measures.Subject(product=product)
    found = _named(text, names)
    return measures.Subject(
        brands=found.get("brand", []),
        countries=found.get("country", []),
        regions=found.get("region", []),
        category=about.category,
        # Not for "the top brand", which is a figure of a country.
        every_brand=not found.get("brand")
        and bool(re.search(r"\bbrands?\b", measures.named(text)[1], re.IGNORECASE)),
        by=by if (by := _broken_down(text)) != "brand" else "",
    )


def _broken_down(text: str) -> str:
    asked = BREAKDOWN.search(text)
    whole = {"countr": "country", "categor": "category"}
    return whole.get(asked[1].lower(), asked[1].lower()) if asked else ""


def with_breakdown(question: str, earlier: Reply | None, names: Names) -> str | None:
    """Complete "break it down by brand" or "and per country?" with what the question was about."""
    question = with_full_places(question)
    asked = _broken_down(question)
    if not asked or not earlier or _named(question, names) or mentioned(question, names).category:
        return None
    wanted, text = measures.named(BREAKDOWN.sub(" ", question))
    words = set(re.findall(r"[a-z]+", text.lower()))
    if words - AROUND - set("break broken down split into".split()):
        return None
    before = with_full_places(earlier.question)
    if RECENT.search(before) or months.NAMED.search(before):
        return None
    about = _subject(before, names)
    if about.product or not (about or about.every_brand):
        return None
    wanted = wanted or measures.named(before)[0]
    if asked == "brand":
        about.every_brand, about.brands = True, []
    else:
        about.by = asked
    if asked == "country":
        about.countries = []
    elif asked == "region":
        about.countries, about.regions = [], []
    elif asked == "category":
        about.category = None
    said = f"What is the {measures.titles(wanted)} of" if wanted else "How is"
    return f"{said} {about.text()}{'' if wanted else ' doing'}?"


def _split_measures(question: str, names: Names) -> tuple[list[str], set[str], str]:
    """The figures asked for, the words that are left, and the text without figures and products."""
    for product in names.products:
        question = re.sub(re.escape(product), " ", question, flags=re.IGNORECASE)
    wanted, text = measures.named(question)
    text = BREAKDOWN.sub(" ", text)
    return wanted, _without_names(text, names) - AROUND, text


def with_measure(question: str, earlier: Reply | None, names: Names) -> str | None:
    """Complete "in terms of market share and growth" with what the question before was about.

    It doesn't matter how it is said: it names figures, but nothing that they could belong to.
    """
    question = with_full_places(question)
    wanted, _, text = _split_measures(question, names)
    new = _subject(question, names)
    if not earlier or not wanted or new.brands or new.product or OWN_QUESTION.search(text):
        return None
    before = with_full_places(earlier.question)
    said = measures.titles(wanted)
    if RECENT.search(before) or months.NAMED.search(before):
        if new or RECENT.search(question) or months.NAMED.search(question):
            return None
        return f"{re.sub(r',? for [a-z, ]+$', '', before.rstrip(' ?.'))} for {said}"
    if re.search(r"\d", text) or YEAR.search(text):
        return None
    about = _subject(before, names)
    if earlier.figures and len(earlier.figures.rows) == 1 and not (about.brands or about.product):
        # After "Which brand is the biggest in Germany?", it is about that brand in Germany.
        shown = _subject(" ".join(map(str, earlier.figures.rows[0])), names)
        about.product, about.brands = shown.product, shown.brands
        about.countries = about.countries or shown.countries
        about.regions = about.regions or shown.regions
        about.category = about.category or shown.category
    if new.countries or new.regions:
        about.countries, about.regions = new.countries, new.regions
    about.category = new.category or about.category
    if not about and not about.every_brand:
        return None
    return f"What is the {said} of {about.text()}?"


def _risen_or_fallen(question: str, names: Names) -> Reply | None:
    """Those that lost or gained, for "Which brands are losing market share in India?"."""
    asked = LISTED.search(question)
    if not asked:
        return None
    text = THAN_LAST_YEAR.sub(" ", question[asked.end() :])
    fell, rose = FELL.search(text), ROSE.search(text)
    wanted, left, _ = _split_measures(ROSE.sub(" ", FELL.sub(" ", text)), names)
    # "The most" or "by more than 10%" asks for more than this, so the model has to do it.
    if left or re.search(r"\d", text) or bool(fell) == bool(rose) or len(wanted) > 1:
        return None
    figure, change = {
        "market_share": ("market_share", "share_change_points"),
        "units": ("units", "units_growth"),
        "units_growth": ("units", "units_growth"),
        "revenue": ("revenue", "revenue_growth"),
        "revenue_growth": ("revenue", "revenue_growth"),
    }.get(wanted[0] if wanted else "revenue", ("", ""))
    about = _subject(text, names)
    sort = {"countr": "country", "categor": "category"}.get(asked[1].lower(), asked[1].lower())
    if not figure or about.product or (sort == "brand" and about.brands):
        return None
    if sort == "brand":
        about.every_brand = True
    elif figure == "market_share" and not about.brands:
        return None  # Only a brand has a market share.
    else:
        about.by = sort
    found = measures.look_up(about, [figure] if figure == "market_share" else [figure, change])
    query = f"SELECT * FROM (\n{found.query}\n) AS listed\nWHERE {change} {'<' if fell else '>'} 0"
    figures = sql.run(f"{query}\nORDER BY {change}{'' if fell else ' DESC'}")
    if not figures.rows and not figures.error:
        where = " and ".join([*about.countries, *about.regions])
        what = measures.titles([figure])
        did = "lower" if fell else "higher"
        return Reply(
            question,
            message=f"None. No {sort} has a {did} {what} than last year"
            f"{f' in {where}' if where else ''}.",
        )
    note = "This year so far, compared with the same dates last year."
    part = Part(question, "figures", found.table, [])
    return Reply(question, figures=figures, note=note, parts=[part])


def _look_up(question: str, names: Names) -> Reply | None:
    """The figures of something that is named, or how it is doing. None for any other question."""
    wanted, left, text = _split_measures(question, names)
    about = _subject(question, names)
    doing = re.search(r"\b(doing|do|did|perform\w*|performance|look|looking)\b", text, re.I)
    past = re.search(r"\b(last|previous|prior)\b|\d", text, re.IGNORECASE)
    if left or past or not (wanted or doing):
        return None
    if not (about or about.every_brand or about.by):
        return Reply(question, message=OF_WHAT.format(measures.titles(wanted))) if wanted else None
    found = measures.look_up(about, wanted)
    lacking = ""
    if found.missing:
        lacking = f"I don't have the {measures.titles(found.missing)} of {about.text()}."
    if not found.query:
        return Reply(question, message=lacking)
    part = Part(question, "figures", found.table, [])
    return Reply(question, figures=sql.run(found.query), note=lacking, parts=[part])


def _ranked_or_counted(question: str, names: Names, today: date) -> Reply | None:
    """Rankings, lists and counts, such as "Which two sunscreens sold the most?"."""
    if RECENT.search(question) or SAYING.search(question):
        return None
    about = _subject(question, names)
    owners = [name for name in names.owners if name.lower() in question.lower()]
    month = months.named(question, today)
    if len(month) > 1:
        return None
    text = months.NAMED.sub(" ", question) if month else question
    for name in (about.product, *owners, *about.brands, *about.countries, *about.regions):
        if name:
            text = re.sub(re.escape(name), " ", text, flags=re.IGNORECASE)
    if about.category:
        kind_of = rf"\b{re.escape(about.category)}(?:e?(s))?\b"
        text = re.sub(kind_of, lambda m: f"category_{m[1] or ''}", text, flags=re.IGNORECASE)
    scope = rankings.Scope(
        about.brands,
        owners,
        about.countries,
        about.regions,
        about.category,
        about.product,
        months.first_day(month[0]) if month else None,
    )
    found = rankings.find(text, scope, today.year)
    if not found:
        return None
    note = found.note
    if found.table not in ("mart_price_impact", "mart_review_themes") and not month:
        note = note or "This year so far."
        if not found.note and "last_year" in found.sql:
            note = "This year so far, compared with the same dates last year."
    figures = sql.run(found.sql)
    if not figures.error and all(value is None for row in figures.rows for value in row):
        return Reply(question, message="None. Nothing in the data fits that.")
    asked = re.search(r" LIMIT (\d+)$", found.sql)
    if asked and len(figures.rows) < int(asked[1]) < rankings.LISTED_ROWS:
        count = len(figures.rows)
        note = f"Only {count} {'fits' if count == 1 else 'fit'} that. {note}".strip()
    part = Part(question, "figures", found.table, [])
    return Reply(question, figures=figures, note=note, parts=[part])


def others(question: str, earlier: Reply | None) -> Reply | None:
    """Continue the list of the answer before, for "What about others?". None if it isn't that.

    The query before was already right, so it is changed here and not written again by the model.
    """
    said = " ".join(re.sub(r"[^a-z ]", "", question.lower()).split())
    if not earlier or not MORE.fullmatch(said):
        return None
    query = _query_for_others(earlier.figures.query) if earlier.figures else ""
    figures = sql.run(query) if query else None
    if not figures or figures.error:
        # Without a limit, a list was already shown whole.
        whole = earlier.figures and len(earlier.figures.rows) > 1
        return Reply(question, message="That was the whole list." if whole else NO_LIST)
    if not figures.rows:
        return Reply(question, message="There are no others. That was the whole list.")
    return Reply(earlier.question, figures=figures, parts=earlier.parts, listed=earlier.listed)


def against_others(question: str, earlier: Reply | None, names: Names) -> Reply | None:
    """Put a name next to the others, for "compare it with the others". None if it isn't that."""
    question = with_full_places(question)
    asked = AGAINST_OTHERS.fullmatch(question)
    if not asked:
        return None
    about, before = _subject(asked["what"], names), question
    if not about:
        figures = earlier.figures if earlier else None
        if not figures or not figures.rows:
            return Reply(question, message=NO_OTHERS)
        limit = re.search(r"\bLIMIT (\d+)(?: OFFSET \d+)?$", figures.query, re.IGNORECASE)
        if limit:
            # The same ranking, but further down. The name is at the top of it.
            most = max(COMPARED_ROWS, int(limit[1]) + MORE_ROWS)
            shown = sql.run(f"{figures.query[: limit.start()]}LIMIT {most}")
            return Reply(
                earlier.question,
                figures=shown,
                note=f"The first {most}." if len(shown.rows) == most else "",
                parts=earlier.parts,
                listed=earlier.listed,
            )
        if len(figures.rows) > 1:
            return Reply(question, message="The last answer already shows them side by side.")
        before = with_full_places(earlier.question)
        if RECENT.search(before) or months.NAMED.search(before):
            return Reply(question, message=NO_OTHERS)
        about = _subject(before, names)
        if not about:
            about = _subject(" ".join(map(str, figures.rows[0])), names)

    wanted = measures.named(before)[0]
    about.by = ""
    if about.product:
        # Every product of the category would be a long list, so show the biggest ones.
        category = names.products[about.product][2]
        name, kind = (value.replace("'", "''") for value in (about.product, category))
        table = "mart_product_yoy"
        query = (
            f"SELECT product_name, {', '.join(measures.OVERVIEW[table])} FROM {table}\n"
            f"WHERE category = '{kind}'\n"
            f"ORDER BY (product_name = '{name}') DESC, revenue DESC LIMIT {COMPARED_ROWS}"
        )
        note = f"{about.product}, then the biggest others in {category.lower()}."
    else:
        if about.brands:
            about.brands, about.every_brand = [], True
        elif about.countries:
            about.countries = [n for n, kind in names.places.items() if kind == "country"]
        elif about.regions:
            about.regions = [n for n, kind in names.places.items() if kind == "region"]
        else:
            return Reply(question, message=NO_OTHERS)
        found = measures.look_up(about, wanted)
        if not found.query:
            return Reply(question, message=NO_OTHERS)
        table, query, note = found.table, found.query, ""
    part = Part(question, "figures", table, [])
    return Reply(before, figures=sql.run(query), note=note, parts=[part])


def _names_listed(source: Reply) -> tuple[str, list[str]]:
    """What an answer lists, such as its brands. Empty if it isn't a list with a row for each."""
    shown = source.figures
    found = [column for column in NAME_COLUMNS if column in shown.columns]
    if len(found) > 1 and "category" in found:
        found.remove("category")  # It only describes the brand or product.
    before = with_full_places(source.question)
    if len(shown.rows) < 2 or not found or RECENT.search(before) or months.NAMED.search(before):
        return "", []
    chosen = [row[shown.columns.index(found[0])] for row in shown.rows]
    if (len(found) > 1 and found[0] != "product_name") or len(set(chosen)) < len(chosen):
        return "", []
    return found[0], chosen


def _look_up_listed(
    column: str, chosen: list[str], about: measures.Subject, wanted: list[str]
) -> measures.Lookup:
    """The figures of these brands, places or categories, in the category and place of `about`."""
    about.by, about.every_brand = "", False
    if column == "category":
        about.category, about.by = None, "category"
        wanted = wanted or [*measures.SALES[:4], "rating", "return_rate"]
        found = measures.look_up(about, wanted)
        if found.query:
            inside = measures.listed(column, chosen)
            found.query = f"SELECT * FROM (\n{found.query}\n) AS listed\nWHERE {inside}"
            found.query += f"\nORDER BY {wanted[0]} DESC"
        return found
    if column == "brand":
        about.brands = chosen
    elif column == "country":
        about.countries, about.regions = chosen, []
    else:
        about.countries, about.regions = [], chosen
    return measures.look_up(about, wanted)


def whole_list(question: str, earlier: Reply | None, names: Names) -> Reply | None:
    """The figures of everything in the list before, for "how are they performing globally?"."""
    question = with_full_places(question)
    source = earlier.listed if earlier and earlier.listed else earlier
    if not source or not source.figures or not THEY.search(question) or re.search(r"\d", question):
        return None
    column, chosen = _names_listed(source)
    wanted, left, text = _split_measures(WORLDWIDE.sub(" ", question), names)
    left -= GROWING | set("these those ones all".split())
    new = _subject(question, names)
    if not column or left or new.brands or new.product or new.category or new.by:
        return None
    if not wanted and not re.search(r"\b(do|doing|perform\w*|grow\w*|look\w*)\b", text, re.I):
        return None
    placed = new.countries or new.regions
    if placed and column == "product_name":
        return Reply(question, message=NO_SUCH_SPLIT)
    if placed and column not in ("brand", "category"):
        return None
    if column == "category" and "market_share" in wanted:
        return None  # Only brands have one.

    about = _subject(with_full_places(source.question), names)
    if placed or WORLDWIDE.search(question):
        about.countries, about.regions = new.countries, new.regions
    if column == "product_name":
        about.category = None  # The names of the products say it.
        table = "mart_product_yoy"
        columns = wanted or measures.OVERVIEW[table]
        if set(columns) - set(measures.KNOWN[table]) or "market_share" in columns:
            return None
        query = f"SELECT product_name, {', '.join(columns)} FROM {table}"
        query += f" WHERE {measures.listed(column, chosen)} ORDER BY {columns[0]} DESC"
    else:
        lookup = _look_up_listed(column, chosen, about, wanted)
        if lookup.missing or not lookup.query:
            return None
        table, query = lookup.table, lookup.query
    what = f"{about.category} {NAME_COLUMNS[column]}" if about.category else NAME_COLUMNS[column]
    local = column in ("brand", "category")
    places = [*about.countries, *about.regions] if local else []
    where = f" in {' and '.join(places)}" if places else ""
    meant = f"How are these {len(chosen)} {what} doing{where}?"
    if wanted:
        meant = f"What is the {measures.titles(wanted)} of these {len(chosen)} {what}{where}?"
    return Reply(
        meant,
        figures=sql.run(query),
        note="This year so far, compared with the same dates last year.",
        parts=[Part(meant, "figures", table, [])],
    )


def from_list(question: str, earlier: Reply | None, names: Names) -> Reply | None:
    """Pick from the list of the answer before, for "which is performing best?".

    Only the names in that list count, so the query is made here and not by the model.
    """
    # "And the worst?" is about the same list.
    source = earlier.listed if earlier and earlier.listed else earlier
    if not source or not source.figures or not OF_THE_LIST.match(question):
        return None
    column, chosen = _names_listed(source)
    if not column:
        return None
    before = with_full_places(source.question)

    wanted, text = measures.named(question)
    said = set(re.findall(r"[a-z]+", question.lower()))
    left = set(re.findall(r"[a-z]+", text.lower())) - FILLER - HIGHEST - LOWEST - GROWING - SELLING
    left -= set("which who one ones these those list above has have been year".split())
    low, high = said & LOWEST, said & HIGHEST
    if left or re.search(r"\d", question) or bool(low) == bool(high) or len(wanted) > 1:
        return None
    by_growth = said & GROWING or (low and not said & SELLING)
    figure = wanted[0] if wanted else "revenue_growth" if by_growth else "revenue"
    columns = ["revenue", "revenue_growth"] if figure == "revenue_growth" else [figure]

    if column == "product_name":
        if figure not in measures.KNOWN["mart_product_yoy"]:
            return None
        table = "mart_product_yoy"
        query = (
            f"SELECT product_name, {', '.join(columns)} FROM {table}"
            f" WHERE {measures.listed(column, chosen)}"
        )
    else:
        if column == "category" and "market_share" in columns:
            return None
        lookup = _look_up_listed(column, chosen, _subject(before, names), columns)
        if lookup.missing or not lookup.query:
            return None
        table, query = lookup.table, lookup.query
    # Few returns are good, so the best return rate is the lowest one.
    upwards = bool(low) != (figure == "return_rate" and bool(said & {"best", "worst"}))
    several = said & {"are", "were", "ones", "have"}
    figures = sql.run(
        f"SELECT * FROM (\n{query}\n) AS listed\nWHERE {figure} IS NOT NULL\n"
        f"ORDER BY {figure} {'ASC' if upwards else 'DESC'} LIMIT {5 if several else 1}"
    )
    meant = (
        f"Which of these {len(chosen)} {NAME_COLUMNS[column]} {'have' if several else 'has'} the "
        f"{'lowest' if upwards else 'highest'} {measures.titles([figure])}?"
    )
    note = ""
    if figure == "revenue_growth" and not wanted:
        note = 'By growth on last year. For size, ask "which sells the most?"'
    part = Part(meant, "figures", table, [])
    return Reply(
        meant, figures=figures, note=note, parts=[part], listed=None if several else source
    )


def our_list(question: str, ours: list[str], names: Names) -> Reply | None:
    """The brands or products of the analyst's own company, for "what shampoos do we have?"."""
    asked = OUR_LIST.fullmatch(question.strip())
    if not asked or not (asked["our"] or asked["have"]):
        return None
    what = asked["what"].strip()
    category = mentioned(what, names).category
    if _without_names(what, names) - {"products", "product", "brands", "brand"}:
        return None
    if re.search(r"\bbrands?\b", what, re.IGNORECASE) and not category:
        table, shown = "mart_brand_scorecard", "brand, revenue, revenue_growth"
    else:
        table, shown = "mart_product_yoy", "product_name, revenue, revenue_growth"
    where = measures.listed("brand", ours)
    where += f" AND {measures.listed('category', [category])}" if category else ""
    return Reply(
        question,
        figures=sql.run(f"SELECT {shown} FROM {table} WHERE {where} ORDER BY revenue DESC"),
        note=f"Only your brands: {', '.join(ours)}.",
        parts=[Part(question, "figures", table, [])],
    )


def with_our_brands(question: str, ours: list[str], names: Names) -> str:
    """Put the company's brands in the place of "we", if the figures can then be looked up."""

    def put(said: re.Match) -> str:
        return " and ".join(ours) + ("" if said[0].lower() == "we" else "'s")

    text = WE_SOLD.sub(lambda m: f"what is the {m[1] or 'revenue'} of we", question)
    text = OUR.sub(put, re.sub(r"\b(our|my) brands?\b", "we", text, flags=re.IGNORECASE))
    if text == question or _named(question, names).get("brand"):
        return question
    wanted, left, _ = _split_measures(text, names)
    doing = re.search(r"\b(doing|do|perform\w*)\b", text, re.IGNORECASE)
    return text if not left and (wanted or doing) else question


def _query_for_others(query: str) -> str:
    """The next rows of a list, or the figure of one name for all the others. Empty if neither."""
    if limit := re.search(r"\bLIMIT (\d+)(?: OFFSET (\d+))?$", query, re.IGNORECASE):
        shown = int(limit[1]) + int(limit[2] or 0)
        return f"{query[: limit.start()]}LIMIT {MORE_ROWS} OFFSET {shown}"
    one = re.fullmatch(
        r"SELECT (.+?) FROM (?:marts\.)?(\w+) WHERE (\w+) = ('(?:[^']|'')+')", query, re.I | re.S
    )
    if not one or ONE_ROW_EACH.get(one[2]) != one[3]:
        return ""
    figures = re.sub(rf"^{one[3]}\s*,\s*", "", one[1])
    return f"SELECT {one[3]}, {figures} FROM {one[2]} WHERE {one[3]} <> {one[4]} ORDER BY 2 DESC"


def small_talk(text: str) -> str:
    said = re.sub(r"[^a-z ]", "", text.lower()).strip()
    return next((reply for words, reply in SMALL_TALK.items() if re.fullmatch(words, said)), "")


def missing(text: str) -> str:
    """Why the data can't answer this, or an empty text."""
    text = with_full_places(text).replace("United States", "the country")
    found = (
        why for words, why in NOT_IN_THE_DATA.items() if re.search(rf"\b({words})\b", text, re.I)
    )
    return next(found, "")


def answer(question: str) -> Reply:
    question = with_full_places(question)
    if message := small_talk(question) or missing(question):
        return Reply(question, message=message)
    names, known, today = load()
    reply = _months(question, names, today) or _risen_or_fallen(question, names)
    reply = reply or _look_up(question, names)
    reply = reply or _share_in_a_place(question, names)
    if reply := reply or _ranked_or_counted(question, names, today):
        return reply
    if COMPARE.search(question):
        if figures := _comparison(question, names):
            table = re.search(r"FROM (\w+)", figures.query)[1]
            return Reply(question, figures=figures, parts=[Part(question, "figures", table, [])])
        # Only if "it" is all there is. "The 3 months before that" is a question of its own.
        unclear = re.search(r"\b(it|them|that)\b", question, re.IGNORECASE)
        if unclear and not _without_names(question, names) - FILLER - YEAR_WORDS:
            return Reply(question, message=NOT_BOTH)
    reply = Reply(question, parts=understand(question, names))
    if max(part.ranked[0][0] for part in reply.parts) < CLOSE_ENOUGH:
        return Reply(question, message=f"Sorry, I can't answer that. {CAN_DO}")
    if all(part.source == "figures" for part in reply.parts) and not _subject(question, names):
        # Without this, the answer would be about whatever the closest example is about.
        if not ABOUT_THE_MARKET.search(question):
            return Reply(question, message=UNCLEAR)
    whole = mentioned(question, names)
    local = ABOUT_PLACES.search(question) or whole.country or whole.region
    if local and NOT_BY_PLACE.search(question) and any(p.source == "figures" for p in reply.parts):
        return Reply(question, message=NO_SUCH_SPLIT)
    for part in reply.parts:
        if part.source == "figures":
            ranked = _ranked_or_counted(part.text, names, today)
            if ranked and ranked.figures:
                reply.figures, reply.note = ranked.figures, ranked.note
                continue
            reply.figures = _figures(part.text, part.ranked, part.kind, names, known, today)
            if asked := RECENT.search(part.text):
                count, end, _ = months.window(asked, today)
                reply.note = f"{months.span(end - count, end)}."
            continue
        about = whole if whole.brand else _from_figures(reply.figures, names)
        reply.filter = reviews.Filter(
            about.brand,
            whole.category or about.category,
            about.product_id,
            STARS[part.kind],
            whole.country,
            whole.region,
        )
        reply.found = reviews.search(masked(part.text, names), reply.filter)
        if reply.found.reviews:
            reply.summary = summarise(part.text, reply.found.reviews)
    return reply
