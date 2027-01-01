from datetime import date

import pytest

from finny.assistant import answer, rankings, sql
from finny.assistant.rankings import Scope

NAMES = answer.Names(
    ["Corvane", "Tindrel"],
    ["Body wash", "Shampoo"],
    {"Corvane Repair Shampoo 400ml": ("P00001", "Corvane", "Shampoo")},
    {"Germany": "country", "North Europe": "region"},
    ["Castellan Brands", "Northmere Group"],
)


@pytest.fixture
def query(monkeypatch):
    """The query for a question, or an empty text if the code leaves it to the model."""
    monkeypatch.setattr(sql, "run", lambda query: sql.Answer(query, rows=[(1,)]))

    def ask(question):
        reply = answer._ranked_or_counted(question, NAMES, date(2026, 10, 7))
        return " ".join(reply.figures.query.split()) if reply else ""

    return ask


def test_what_is_ranked_is_what_was_asked(query):
    found = query("Which brand leads the body wash category in units?")
    assert "SELECT brand, sum(units) AS units" in found
    assert "category IN ('Body wash')" in found and found.endswith("DESC, brand LIMIT 1")
    found = query("What is the best-selling shampoo?")
    assert "SELECT product_name" in found and "category IN ('Shampoo')" in found
    found = query("Which three Corvane products fell the most?")
    assert "brand IN ('Corvane')" in found and "NOT is_new" in found
    assert "revenue_growth < 0 ORDER BY revenue_growth, product_name LIMIT 3" in found
    assert "owner IN ('Northmere Group')" in query("Which Northmere Group brand sells the most?")


def test_the_best_figure_is_not_always_the_highest(query):
    assert "ORDER BY return_rate, " in query("Which country has the best return rate?")
    assert "ORDER BY return_rate DESC" in query("Which country has the highest return rate?")
    assert "return_rate_change < 0" in query("Which brands improved their return rate?")
    assert "ORDER BY rating DESC" in query("Which brand has the best rating?")
    assert "ORDER BY price_index, " in query("Which is the cheapest brand?")


def test_lost_dollars_are_not_lost_percent(query):
    assert "revenue_difference" in query("Which two products lost the most revenue in dollars?")
    assert "revenue_growth" in query("Which two products lost the most revenue in percent?")


def test_products_and_brands_are_counted(query):
    assert "count(*) AS products FROM mart_product_yoy" in query("How many shampoos are on sale?")
    assert "price_index > 1" in query("How many brands are priced above the market average?")
    assert "WHERE revenue_growth < 0" in query("How many countries sold less than last year?")
    found = query("How many negative reviews did Corvane get about scent?")
    assert "sum(negative_reviews)" in found and "theme = 'scent'" in found
    assert "month_start" not in found


def test_a_plain_list_has_what_was_asked_for(query):
    for question in (
        "What all shampoos are on sale?",
        "list the shampoos",
        "Which shampoos exist?",
    ):
        found = query(question)
        assert found.startswith("SELECT product_name, revenue, revenue_growth"), question
        assert "category IN ('Shampoo')" in found and "LIMIT" not in found
    assert "brand IN ('Corvane')" in query("Which products does Corvane sell?")
    found = query("List all brands in Germany")
    assert found.startswith("SELECT brand, sum(revenue)") and "country IN ('Germany')" in found
    assert not query("Which products are on sale in Germany?")
    assert not query("Which brands have problems?")


def test_price_changes_have_a_table_of_their_own(query):
    found = query("What was the largest price rise for a Corvane product?")
    assert "price_change > 0" in found and "ORDER BY price_change DESC" in found
    found = query(
        "How many units did Tindrel sell in the 4 weeks after its price changes in May 2026?"
    )
    assert "sum(units_after)" in found
    assert "change_date >= '2026-05-01' AND change_date < '2026-06-01'" in found
    found = query("Which price increase in December 2025 hurt units the most?")
    assert "change_date < '2026-01-01'" in found and "ORDER BY units_change, " in found


@pytest.mark.parametrize(
    "question",
    [
        "Which brand sells more than Corvane?",
        "Which products did not grow?",
        "Which brand fell the least?",
        "Which product sells best in Germany?",
        "How many people bought Corvane?",
        "Which brand has the best packaging?",
        "Which brand sold the most in the last 3 months?",
        "Which shampoo or body wash sells the most?",
        "How many units did Corvane and Tindrel sell?",
        "Is Corvane good?",
    ],
)
def test_a_question_that_is_not_fully_understood_is_left_to_the_model(query, question):
    assert not query(question)


def test_nothing_found_is_said(monkeypatch):
    monkeypatch.setattr(sql, "run", lambda query: sql.Answer(query, rows=[]))
    reply = answer._ranked_or_counted("Which brands lost units?", NAMES, date(2026, 10, 7))
    assert reply.message.startswith("None") and not reply.figures
    monkeypatch.setattr(sql, "run", lambda query: sql.Answer(query, rows=[("Corvane", -5)]))
    reply = answer._ranked_or_counted("Which two brands lost units?", NAMES, date(2026, 10, 7))
    assert not reply
    reply = answer._ranked_or_counted(
        "Which two brands lost the most units?", NAMES, date(2026, 10, 7)
    )
    assert reply.note.startswith("Only 1 fits that.")


def test_a_share_needs_the_other_brands():
    found = rankings.find("how much market share did lose", Scope(brands=["Corvane"]), 2026)
    assert "AS shares WHERE brand IN ('Corvane')" in found.sql
    inner = found.sql.split(") AS shares")[0]
    assert "Corvane" not in inner
