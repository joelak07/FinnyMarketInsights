"""The planted events must be strong enough for the reports to find later."""

from collections import Counter, defaultdict
from datetime import date

import pytest

from finny.history import day_totals
from finny.market import CATEGORY_MOVE, LAUNCH, PRICE_RISE, RECIPE_CHANGE, Market, days


def brand_share(market, brand, start, end):
    totals = Counter()
    for day in days(start, end):
        totals.update(day_totals(market, day, market.day(day).sales)["revenue_by_brand"])
    return float(totals[brand] / sum(totals.values()))


def test_the_same_day_is_always_identical(market):
    day = date(2026, 4, 1)
    again = Market().day(day)
    assert again == market.day(day)
    assert Market(seed=8).day(day) != again


def test_price_changes_replay_to_the_shelf_price(market):
    """Applying every change since the start must give today's prices."""
    prices = {}
    for day in days(date(2025, 1, 1), date(2025, 3, 1)):
        for change in market.day(day).prices.to_pylist():
            prices[change["product_id"], change["retailer_id"]] = change["new_price"]
    stores = {s["store_id"]: s["retailer_id"] for s in market.store_list().to_pylist()}
    for sale in market.day(date(2025, 2, 28)).sales.to_pylist():
        assert sale["unit_price"] == prices[sale["product_id"], stores[sale["store_id"]]]


def test_price_rise_costs_the_brand_market_share(market):
    before = brand_share(market, PRICE_RISE["brand"], date(2025, 3, 1), date(2025, 3, 29))
    after = brand_share(market, PRICE_RISE["brand"], date(2026, 3, 1), date(2026, 3, 29))
    assert after < before - 0.01


def test_recipe_change_lowers_ratings_and_raises_scent_complaints(market):
    product = market.planted_events["recipe_change"]["product_id"]
    ratings, scent = defaultdict(list), Counter()
    change = RECIPE_CHANGE["date"]
    for day in days(date(2025, 11, 1), date(2026, 5, 1)):
        for review in market.day(day).reviews.to_pylist():
            if review["product_id"] == product:
                ratings[day >= change].append(review["rating"])
                bad = "smell is harsh" in review["review_text"]
                scent[day >= change] += bad or "stand the scent" in review["review_text"]
    old, new = ratings[False], ratings[True]
    assert sum(new) / len(new) < sum(old) / len(old) - 1
    assert scent[True] / len(new) > 3 * scent[False] / len(old)


def test_new_sunscreen_takes_share_from_zero(market):
    def share(day):
        listed = market.product_list(day).to_pylist()
        brand = {p["product_id"]: p["brand"] for p in listed if p["category"] == "Sunscreen"}
        lines = Counter(brand.get(p) for p in market.day(day).sales["product_id"].to_pylist())
        del lines[None]
        return lines[LAUNCH["brand"]] / sum(lines.values())

    assert share(date(2026, 4, 30)) == 0
    assert share(date(2026, 6, 15)) > 0.05


def test_moved_product_changes_category_only_from_its_date(market):
    product = market.planted_events["category_move"]["product_id"]

    def category(day):
        rows = market.product_list(day).to_pylist()
        return next(r["category"] for r in rows if r["product_id"] == product)

    assert category(date(2026, 6, 30)) == CATEGORY_MOVE["from"]
    assert category(date(2026, 7, 1)) == CATEGORY_MOVE["to"]


@pytest.mark.parametrize("day", [date(2025, 7, 1), date(2026, 7, 1)])
def test_prices_are_whole_cents_above_zero(market, day):
    assert (market.price_cents(day) > 0).all()
