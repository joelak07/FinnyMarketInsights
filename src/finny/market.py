"""The simulated personal care market.

Every function is a pure function of the seed and a date. Asking for the same day
twice always gives the same events with the same IDs, which is what makes restarts
and rebuilds testable.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from functools import cached_property, lru_cache

import numpy as np
import pyarrow as pa

from finny import contracts

HISTORY_START = date(2025, 1, 1)
LIVE_START = date(2026, 10, 1)

CATEGORIES = ["Shampoo", "Body wash", "Face cream", "Sunscreen"]
# Share of all sales lines, average price in USD, seasonal swing, peak day of the year.
CATEGORY_PROFILE = {
    "Shampoo": (0.32, 9.0, 0.03, 15),
    "Body wash": (0.30, 7.0, 0.05, 190),
    "Face cream": (0.24, 22.0, 0.12, 10),
    "Sunscreen": (0.14, 14.0, 0.75, 190),
}
# Brand: (owner, relative size, price level)
BRANDS = {
    "Avelisse": ("Northmere Group", 1.5, 1.15),
    "Dewmarrow": ("Northmere Group", 0.9, 0.95),
    "Tindrel": ("Northmere Group", 0.7, 0.80),
    "Corvane": ("Castellan Brands", 1.4, 1.05),
    "Halcyra": ("Castellan Brands", 1.0, 1.40),
    "Oakhollow": ("Castellan Brands", 0.6, 0.85),
    "Kestrelle": ("Pellworth Co", 1.3, 1.10),
    "Morrowfen": ("Pellworth Co", 0.8, 0.90),
    "Brackwater": ("Pellworth Co", 0.7, 1.00),
    "Fennimore Bay": ("Rivenhall Labs", 1.1, 1.25),
    "Juniper Vale": ("Rivenhall Labs", 0.9, 1.00),
    "Elmsworth": ("Rivenhall Labs", 0.5, 0.75),
}
RETAILERS = {
    "R01": ("Bluecart", 1.6, 0.95),
    "R02": ("Marlow Drugstores", 1.2, 1.06),
    "R03": ("Greenaisle", 1.0, 1.00),
    "R04": ("Harbor & Main", 0.7, 1.10),
    "R05": ("Pennywell", 0.9, 0.90),
}
REGIONS = ["Northeast", "Midwest", "South", "West"]
STORES_PER_RETAILER = 8
PRODUCT_COUNT = 200

PRICE_ELASTICITY = 2.5
PROMOTION_RATE = 0.07
PROMOTION_DISCOUNT = 0.20
RETURN_RATE = 0.02

# Events hidden in the data. The answer key repeats them for the tests to find.
PRICE_RISE = {"brand": "Avelisse", "date": date(2026, 3, 1), "increase": 0.12}
RECIPE_CHANGE = {"brand": "Corvane", "category": "Shampoo", "date": date(2026, 2, 1)}
LAUNCH = {"brand": "Kestrelle", "category": "Sunscreen", "date": date(2026, 5, 1), "products": 3}
CATEGORY_MOVE = {
    "brand": "Halcyra",
    "from": "Face cream",
    "to": "Sunscreen",
    "date": date(2026, 7, 1),
}
DOUBLE_DELIVERY = {"retailer_id": "R03", "date": date(2026, 8, 12)}

PRODUCT_WORDS = {
    "Shampoo": ["Daily", "Repair", "Volume", "Moisture", "Clarifying", "Colour Care"],
    "Body wash": ["Fresh", "Oat Milk", "Citrus", "Sensitive", "Sea Mineral", "Almond"],
    "Face cream": ["Day", "Night", "Hydrating", "Barrier", "Firming", "Light"],
    "Sunscreen": ["SPF 30", "SPF 50", "Sport SPF 50", "Kids SPF 50", "Matte SPF 30", "Face SPF 50"],
}
PACK_SIZES = {
    "Shampoo": [250, 400, 700],
    "Body wash": [250, 500, 750],
    "Face cream": [30, 50, 75],
    "Sunscreen": [50, 100, 200],
}

REVIEW_THEMES = {
    "scent": (
        ["Lovely light scent that isn't overpowering.", "Smells wonderful all day."],
        ["The smell is harsh and chemical.", "I can't stand the scent."],
    ),
    "texture": (
        ["The texture is smooth and easy to spread.", "Feels silky, never greasy."],
        ["Leaves a sticky, greasy film.", "Too thick and hard to rinse off."],
    ),
    "results": (
        ["It really works and I noticed a difference in a week.", "Does exactly what it promises."],
        ["It did nothing for me.", "I saw no difference after a month."],
    ),
    "value": (
        ["Great value for the size.", "Worth every dollar."],
        ["Far too expensive for what it is.", "The price keeps going up and it isn't worth it."],
    ),
    "packaging": (
        ["The pump works well and nothing leaks.", "Handy bottle that travels well."],
        ["The cap broke on day one.", "It leaked all over the box."],
    ),
    "skin feel": (
        ["Gentle on my sensitive skin.", "No irritation at all."],
        ["It made my skin itchy and red.", "Gave me a rash within two days."],
    ),
}
THEMES = list(REVIEW_THEMES)
OPENERS = {
    1: ["Very disappointed.", "Avoid this one.", "Sent it back."],
    2: ["Not great.", "Expected better.", "Won't buy again."],
    3: ["It's okay.", "Mixed feelings.", "Average."],
    4: ["Good product.", "Pretty happy with it.", "Would buy again."],
    5: ["Love it!", "My new favourite.", "Excellent."],
}

_CATALOGUE, _DAY, _PROMOTION, _REVIEW = range(4)
_DAY_MS = 86_400_000


def midnight_ms(day: date) -> int:
    return int(datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp()) * 1000


def days(start: date, end: date) -> list[date]:
    """Every day from start up to, but not including, end."""
    return [start + timedelta(days=n) for n in range((end - start).days)]


@dataclass(frozen=True)
class Day:
    """Everything that happened in the market on one day, sorted by time."""

    sales: pa.Table
    reviews: pa.Table
    prices: pa.Table


class Market:
    def __init__(self, seed: int = 7, lines_per_day: int = 10_000, reviews_per_day: int = 100):
        self.seed = seed
        self.lines_per_day = lines_per_day
        self.reviews_per_day = reviews_per_day
        self.retailer_ids = list(RETAILERS)
        self._build_catalogue()

    def _rng(self, *key: int) -> np.random.Generator:
        return np.random.default_rng([self.seed, *key])

    # Catalogue ---------------------------------------------------------------

    def _build_catalogue(self) -> None:
        rng = self._rng(_CATALOGUE)
        launches = LAUNCH["products"]
        slots = [
            (brand, category)
            for category in CATEGORIES
            for brand in BRANDS
            # This brand enters the category later, as a planted event.
            if (brand, category) != (LAUNCH["brand"], LAUNCH["category"])
        ]
        rows = [slots[i % len(slots)] for i in range(PRODUCT_COUNT - launches)]
        rows += [(LAUNCH["brand"], LAUNCH["category"])] * launches

        self.brand = np.array([brand for brand, _ in rows])
        self.category = np.array([category for _, category in rows])
        self.owner = np.array([BRANDS[brand][0] for brand in self.brand])
        self.product_ids = np.array([f"P{i + 1:05d}" for i in range(PRODUCT_COUNT)])

        seen: dict[tuple[str, str], int] = {}
        self.names, self.pack_size = [], []
        for brand, category in rows:
            n = seen[brand, category] = seen.get((brand, category), -1) + 1
            words = PRODUCT_WORDS[category]
            size = PACK_SIZES[category][n % 3]
            self.names.append(f"{brand} {words[n % len(words)]} {category} {size}ml")
            self.pack_size.append(size)

        brand_size = np.array([BRANDS[b][1] for b in self.brand])
        price_level = np.array([BRANDS[b][2] for b in self.brand])
        category_price = np.array([CATEGORY_PROFILE[c][1] for c in self.category])
        self.popularity = brand_size * rng.lognormal(0, 0.6, PRODUCT_COUNT)
        self.base_price = category_price * price_level * rng.uniform(0.8, 1.25, PRODUCT_COUNT)
        self.trend = rng.normal(0, 0.06, PRODUCT_COUNT)
        self.quality = rng.normal(4.2, 0.35, PRODUCT_COUNT)

        self.launch_date = np.array([date(2020, 1, 1)] * PRODUCT_COUNT, dtype=object)
        new = slice(PRODUCT_COUNT - launches, None)
        self.launch_date[new] = LAUNCH["date"]
        self.popularity[new] = 2.5
        self.quality[new] = 4.6

        self.changed_product = self._best_seller(RECIPE_CHANGE["brand"], RECIPE_CHANGE["category"])
        self.moved_product = self._best_seller(CATEGORY_MOVE["brand"], CATEGORY_MOVE["from"])
        self.names[self.moved_product] = "Halcyra Daily Face Cream with SPF 30 50ml"
        self.quality[self.changed_product] = 4.4

        self.store_ids = np.array(
            [f"S{i + 1:03d}" for i in range(len(RETAILERS) * STORES_PER_RETAILER)]
        )
        self.store_retailer = np.repeat(np.arange(len(RETAILERS)), STORES_PER_RETAILER)
        self.store_region = np.array([REGIONS[i % 4] for i in range(len(self.store_ids))])
        size = np.array([r[1] for r in RETAILERS.values()])[self.store_retailer]
        size = size * rng.uniform(0.6, 1.4, len(size))
        self.store_share = size / size.sum()

    def _best_seller(self, brand: str, category: str) -> int:
        candidates = np.flatnonzero((self.brand == brand) & (self.category == category))
        return int(candidates[np.argmax(self.popularity[candidates])])

    def product_list(self, day: date) -> pa.Table:
        """The product list file for one day. A product appears from its launch date."""
        listed = np.array([launched <= day for launched in self.launch_date])
        category = self.category.astype(object)
        if day >= CATEGORY_MOVE["date"]:
            category[self.moved_product] = CATEGORY_MOVE["to"]
        columns = {
            "file_date": [day] * PRODUCT_COUNT,
            "product_id": self.product_ids,
            "product_name": self.names,
            "brand": self.brand,
            "owner": self.owner,
            "category": category,
            "pack_size_ml": self.pack_size,
            "launch_date": self.launch_date,
        }
        schema = contracts.load("product_list").arrow_schema
        return pa.table(columns, schema=schema).filter(pa.array(listed))

    def store_list(self) -> pa.Table:
        columns = {
            "store_id": self.store_ids,
            "retailer_id": [self.retailer_ids[r] for r in self.store_retailer],
            "retailer_name": [RETAILERS[self.retailer_ids[r]][0] for r in self.store_retailer],
            "region": self.store_region,
        }
        return pa.table(columns, schema=contracts.load("store_list").arrow_schema)

    # Prices ------------------------------------------------------------------

    @lru_cache(maxsize=8)  # noqa: B019 - one Market lives for the whole run
    def _promotions(self, week_start: date) -> np.ndarray:
        rng = self._rng(_PROMOTION, week_start.toordinal())
        return rng.random((PRODUCT_COUNT, len(RETAILERS))) < PROMOTION_RATE

    def on_promotion(self, day: date) -> np.ndarray:
        """Products by retailers. Promotions run from Monday to Sunday."""
        return self._promotions(day - timedelta(days=day.weekday()))

    def list_price(self, day: date) -> np.ndarray:
        """Price per product in USD before retailer differences and promotions."""
        price = self.base_price * (1.02 if day >= date(2026, 1, 15) else 1.0)
        if day >= PRICE_RISE["date"]:
            price = np.where(
                self.brand == PRICE_RISE["brand"], price * (1 + PRICE_RISE["increase"]), price
            )
        return price

    def price_cents(self, day: date) -> np.ndarray:
        """Shelf price in cents, products by retailers."""
        retailer_level = np.array([r[2] for r in RETAILERS.values()])
        price = self.list_price(day)[:, None] * retailer_level
        price = np.where(self.on_promotion(day), price * (1 - PROMOTION_DISCOUNT), price)
        return np.rint(price * 100).astype(np.int64)

    # Demand ------------------------------------------------------------------

    def _seasonality(self, day: date) -> dict[str, float]:
        day_of_year = day.timetuple().tm_yday
        return {
            category: 1 + swing * np.cos(2 * np.pi * (day_of_year - peak) / 365)
            for category, (_, _, swing, peak) in CATEGORY_PROFILE.items()
        }

    def demand(self, day: date) -> np.ndarray:
        """Expected sales lines per product and retailer on one day."""
        years = (day - HISTORY_START).days / 365
        attraction = self.popularity * np.exp(self.trend * years)
        attraction = attraction * np.array([launched <= day for launched in self.launch_date])
        if day >= RECIPE_CHANGE["date"]:
            attraction[self.changed_product] *= 0.75

        # Shoppers compare a product with its usual price, so promotions pull them in.
        usual = self.base_price * (1.02 if day >= date(2026, 1, 15) else 1.0)
        relative = self.list_price(day) / usual
        effect = np.where(self.on_promotion(day), 1 - PROMOTION_DISCOUNT, 1.0) * relative[:, None]
        weight = attraction[:, None] * effect**-PRICE_ELASTICITY

        weekday = [0.92, 0.90, 0.93, 0.97, 1.08, 1.18, 1.02][day.weekday()]
        season = self._seasonality(day)
        result = np.zeros_like(weight)
        for category, (share, *_) in CATEGORY_PROFILE.items():
            rows = self.category == category
            total = self.lines_per_day * share * season[category] * weekday * 1.03**years
            # Each retailer splits its own shoppers between the products it sells.
            result[rows] = total * weight[rows] / weight[rows].sum(axis=0)
        return result

    # Events ------------------------------------------------------------------

    def day(self, day: date) -> Day:
        rng = self._rng(_DAY, day.toordinal())
        return Day(self._sales(day, rng), self._reviews(day), self._price_changes(day, rng))

    def _sales(self, day: date, rng: np.random.Generator) -> pa.Table:
        demand = self.demand(day)
        lines = rng.poisson(demand.sum(axis=0).mean())
        receipts = max(1, round(lines / 1.6))
        store = rng.choice(len(self.store_ids), receipts, p=self.store_share)
        hours = np.exp(-(((np.arange(24) - 16) / 5.0) ** 2)) + 0.02
        hour = rng.choice(24, receipts, p=hours / hours.sum())
        time = midnight_ms(day) + hour * 3_600_000 + rng.integers(0, 3_600_000, receipts)
        receipt = np.sort(rng.integers(0, receipts, lines))
        # Ordering receipts by time makes the lines come out in time order too.
        order = np.argsort(time)
        store, time = store[order][receipt], time[order][receipt]
        retailer = self.store_retailer[store]

        product = np.empty(lines, dtype=np.int64)
        for r in range(len(RETAILERS)):
            rows = retailer == r
            share = demand[:, r] / demand[:, r].sum()
            product[rows] = rng.choice(PRODUCT_COUNT, rows.sum(), p=share)

        return_rate = np.full(PRODUCT_COUNT, RETURN_RATE)
        if day >= RECIPE_CHANGE["date"]:
            return_rate[self.changed_product] = 3 * RETURN_RATE
        returned = rng.random(lines) < return_rate[product]
        quantity = np.where(returned, 1, 1 + rng.binomial(3, 0.12, lines))
        ids = _hex_ids(rng, lines)
        prefix = f"{day:%Y%m%d}"
        columns = {
            "event_id": ids,
            "event_time": time,
            "receipt_id": [f"{prefix}-{n}" for n in receipt],
            "store_id": self.store_ids[store],
            "product_id": self.product_ids[product],
            "line_type": np.where(returned, "return", "sale"),
            "quantity": quantity,
            "unit_price": self.price_cents(day)[product, retailer],
            "on_promotion": self.on_promotion(day)[product, retailer],
            "currency": ["USD"] * lines,
        }
        return _table("sales_line", columns)

    def _reviews(self, day: date) -> pa.Table:
        # A separate stream of random numbers, so review changes never shift the sales.
        rng = self._rng(_REVIEW, day.toordinal())
        demand = self.demand(day)
        count = rng.poisson(self.reviews_per_day)
        flat = rng.choice(demand.size, count, p=demand.ravel() / demand.sum())
        product, retailer = np.divmod(flat, len(RETAILERS))
        quality = self.quality.copy()
        changed = day >= RECIPE_CHANGE["date"]
        if changed:
            quality[self.changed_product] = 2.6
        rating = np.clip(np.rint(rng.normal(quality[product], 1.0)), 1, 5).astype(int)
        texts = [
            self._review_text(rng, int(stars), changed and p == self.changed_product)
            for p, stars in zip(product, rating, strict=True)
        ]
        columns = {
            "review_id": _hex_ids(rng, count),
            "event_time": midnight_ms(day) + np.sort(rng.integers(0, _DAY_MS, count)),
            "product_id": self.product_ids[product],
            "retailer_id": [self.retailer_ids[r] for r in retailer],
            "reviewer_id": _hex_ids(rng, count, 8),
            "rating": rating,
            "review_text": texts,
            "verified_purchase": rng.random(count) < 0.85,
        }
        return _table("product_review", columns)

    def _review_text(self, rng: np.random.Generator, stars: int, scent_problem: bool) -> str:
        themes = list(rng.choice(THEMES, 2, replace=False))
        if scent_problem and stars <= 3 and rng.random() < 0.7:
            themes = ["scent", *[t for t in themes if t != "scent"][:1]]
        parts = [str(rng.choice(OPENERS[stars]))]
        for position, theme in enumerate(themes):
            good, bad = REVIEW_THEMES[theme]
            # Three-star reviews complain first, then find something to like.
            positive = stars >= 4 or (stars == 3 and position == 1)
            parts.append(str(rng.choice(good if positive else bad)))
        return " ".join(parts)

    def _price_changes(self, day: date, rng: np.random.Generator) -> pa.Table:
        """Prices that differ from the day before. The first day sets every price."""
        today, promotion = self.price_cents(day), self.on_promotion(day)
        on_sale = np.array([launched <= day for launched in self.launch_date])
        changed = np.repeat(on_sale[:, None], len(RETAILERS), axis=1)
        if day > HISTORY_START:
            before = day - timedelta(days=1)
            first_day = np.array([launched == day for launched in self.launch_date])
            differs = (today != self.price_cents(before)) | (promotion != self.on_promotion(before))
            changed &= differs | first_day[:, None]
        product, retailer = np.nonzero(changed)
        columns = {
            "event_id": _hex_ids(rng, len(product)),
            "event_time": np.full(len(product), midnight_ms(day)),
            "product_id": self.product_ids[product],
            "retailer_id": [self.retailer_ids[r] for r in retailer],
            "new_price": today[product, retailer],
            "on_promotion": promotion[product, retailer],
            "currency": ["USD"] * len(product),
        }
        return _table("price_change", columns)

    # Answer key --------------------------------------------------------------

    @cached_property
    def planted_events(self) -> dict[str, dict]:
        changed, moved = self.changed_product, self.moved_product
        return {
            "price_rise": {**PRICE_RISE, "expect": "The brand loses market share."},
            "recipe_change": {
                **RECIPE_CHANGE,
                "product_id": str(self.product_ids[changed]),
                "expect": "Ratings fall, and complaints about scent and returns rise.",
            },
            "launch": {
                **LAUNCH,
                "product_ids": [str(p) for p in self.product_ids[-LAUNCH["products"] :]],
                "expect": "The brand takes share in the category from zero.",
            },
            "category_move": {
                **CATEGORY_MOVE,
                "product_id": str(self.product_ids[moved]),
                "expect": "The move alone must not appear as category growth.",
            },
            "double_delivery": {
                **DOUBLE_DELIVERY,
                "expect": "Revenue is counted once, and the duplicates are reported.",
            },
        }


def _hex_ids(rng: np.random.Generator, count: int, size: int = 16) -> list[str]:
    text = rng.bytes(count * size).hex()
    width = size * 2
    return [text[i : i + width] for i in range(0, len(text), width)]


def _table(name: str, columns: dict) -> pa.Table:
    """Build a table that matches a contract. Decimal columns are given in cents."""
    schema = contracts.load(name).arrow_schema
    arrays = []
    for field in schema:
        values = columns[field.name]
        if pa.types.is_decimal(field.type):
            arrays.append(pa.array(np.asarray(values) / 100).cast(field.type))
        elif pa.types.is_timestamp(field.type):
            arrays.append(pa.array(np.asarray(values, dtype=np.int64)).cast(field.type))
        else:
            arrays.append(pa.array(values, type=field.type))
    return pa.Table.from_arrays(arrays, schema=schema)
