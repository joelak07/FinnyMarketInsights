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
from datetime import date
from functools import lru_cache
from pathlib import Path

import yaml

from finny.assistant import ollama, reviews, sql

STARS = {"negative": "low", "positive": "high", "any": "any"}
EXAMPLES_SHOWN = 4
SAYING = re.compile(r"\b(say|says|said|think|critics)\b", re.IGNORECASE)
OPINION_WORDS = {
    "negative": set(
        "dislike dislikes hate hates complain complains complaint complaints problem problems bad "
        "worst poor annoy annoys unhappy disappointed criticise critics criticism wrong irritation "
        "irritate leak leaks leaked broken".split()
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
    r"(hel+o+w*|hal+o+|hi+|hey+|yo|good (morning|afternoon|evening))( there| again)?": (
        f"Hello! {CAN_DO}"
    ),
    r"(many )?(thanks|thank you|thx|cheers)( a lot| so much| very much)?": (
        "You're welcome! Ask me anything else about the market."
    ),
    r"(good)?bye|see you( later)?|good night": "Goodbye!",
    r"help|who are you|what are you|what can (you|i) (do|ask)( you)?": CAN_DO,
}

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
PLACE_TABLES = {"mart_country_scorecard", "mart_region_scorecard", "mart_country_brands"}
ABOUT_PLACES = re.compile(r"\b(countr(y|ies)|regions?|parts? of the world)\b", re.IGNORECASE)
NOT_BY_PLACE = re.compile(
    r"\b(products?|price (change|rise|cut|increase)s?|launch(es|ed)?|months?|monthly)\b", re.I
)
NO_SUCH_SPLIT = (
    "I can't split products, price changes or months by country or region. For a place, I can tell "
    "you about its brands, categories, revenue, growth, ratings and reviews."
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


@dataclass
class Reply:
    question: str
    figures: sql.Answer | None = None
    filter: reviews.Filter | None = None
    found: reviews.Found | None = None
    summary: str = ""
    message: str = ""  # Instead of an answer, when it wasn't a question about the market.
    parts: list[Part] = field(default_factory=list)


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
    return text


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
    return sql.ask(_with_names(question, names), known[table], today, shown, not_named)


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
            _, sort = kind(ranked, "figures", PLACE_TABLES if local else every - PLACE_TABLES)
        return Part(text, source, opinion(text, sort) if source == "reviews" else sort, ranked)

    found = [part(text) for text in parts(question)]
    if len({p.source for p in found}) == 1:
        return [part(question)]
    # One of each is enough, and the figures come first because they can name a brand.
    first = {p.source: p for p in reversed(found)}
    return [first[source] for source in sorted(first)]


def follow_up(question: str, earlier: str | None, names: Names) -> str:
    """Complete "What about Tindrel?" with the question before it, and the new name in it."""
    short = re.match(r"(and|what about|how about|and what about)\b", question.strip(), re.I)
    new, old = mentioned(question, names), mentioned(earlier or "", names)
    if not (earlier and short and len(question.split()) <= 7):
        return question
    text, changed = earlier, False
    for now, before in (
        (new.brand, old.brand),
        (new.category, old.category),
        (new.country or new.region, old.country or old.region),
    ):
        if now and before:
            text = re.sub(re.escape(before), now, text, flags=re.IGNORECASE)
            changed = True
    return text if changed else question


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
    reply = Reply(question, parts=understand(question, names))
    if max(part.ranked[0][0] for part in reply.parts) < CLOSE_ENOUGH:
        return Reply(question, message=f"Sorry, I can't answer that. {CAN_DO}")
    whole = mentioned(question, names)
    local = ABOUT_PLACES.search(question) or whole.country or whole.region
    if local and NOT_BY_PLACE.search(question) and any(p.source == "figures" for p in reply.parts):
        return Reply(question, message=NO_SUCH_SPLIT)
    for part in reply.parts:
        if part.source == "figures":
            reply.figures = _figures(part.text, part.ranked, part.kind, names, known, today)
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
