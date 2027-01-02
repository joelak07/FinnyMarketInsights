"""Open every dashboard page and try its choices.

Those marked `reports` need the finished reports in Postgres: uv run pytest -m reports
"""

import json
import os
import sys
from datetime import date
from pathlib import Path

import pytest

pytest.importorskip("streamlit")

from streamlit.testing.v1 import AppTest  # noqa: E402

DATA = os.environ.get("FINNY_DATA", "data")
FOLDER = Path(__file__).parent.parent / "dashboard"
sys.path.insert(0, str(FOLDER))


def show(title: str) -> None:
    import app

    app.PAGES[title][0]()


def open_page(title: str) -> AppTest:
    page = AppTest.from_function(show, args=(title,), default_timeout=60).run()
    assert not page.exception, page.exception
    return page


@pytest.mark.parametrize("month", range(1, 13))
def test_the_last_three_months_are_always_three(month):
    import app

    start = app.last_months(date(2026, month, 28), 3)
    assert start.day == 1
    assert (2026 - start.year) * 12 + month - start.month == 2


@pytest.mark.reports
def test_the_app_starts_and_shows_how_current_it_is():
    page = AppTest.from_file(FOLDER / "app.py", default_timeout=60).run()
    assert not page.exception
    assert not page.error
    assert page.sidebar.caption[0].value == "Your brands: Corvane, Halcyra, Oakhollow"
    assert "Complete up to" in page.sidebar.caption[1].value
    assert not page.sidebar.selectbox  # There is one company, so there is nothing to choose.


@pytest.mark.reports
@pytest.mark.parametrize(
    "title",
    [
        "Products",
        "Market share",
        "Countries and regions",
        "Brand scorecard",
        "Price changes",
        "Reviews",
    ],
)
def test_every_choice_on_a_page_works(title):
    page = open_page(title)
    for position in range(len(page.selectbox)):
        for option in page.selectbox[position].options[:12]:
            page.selectbox[position].select(option).run()
            assert not page.exception, (option, page.exception)
            if position >= len(page.selectbox):
                break  # This choice has nothing to show, so later boxes are gone.
        page = open_page(title)


@pytest.mark.reports
def test_the_price_page_finds_the_planted_price_rise():
    planted = json.loads(Path(DATA, "answer_key/history.json").read_text("utf-8"))["planted_events"]
    page = open_page("Price changes")
    page.selectbox(key="price_brand").select(planted["price_rise"]["brand"]).run()
    assert "1 March 2026: +12.0%" in page.selectbox[1].value
    assert "hurt Avelisse's revenue" in page.subheader[0].value


@pytest.mark.reports
def test_the_reviews_page_shows_the_scent_complaints_first():
    planted = json.loads(Path(DATA, "answer_key/history.json").read_text("utf-8"))["planted_events"]
    page = open_page("Reviews")
    page.selectbox(key="review_brand").select(planted["recipe_change"]["brand"]).run()
    names = {row["product_id"]: row["product_name"] for _, row in dashboard_products().iterrows()}
    page.selectbox[1].select(names[planted["recipe_change"]["product_id"]]).run()
    assert not page.exception
    assert page.selectbox[3].label == "Look closer at a theme"
    assert page.selectbox[3].value == "scent"


def dashboard_products():
    import reports

    return reports.products()


@pytest.mark.reports
def test_the_question_page_says_when_the_models_are_off(monkeypatch):
    from finny.assistant import ollama

    monkeypatch.setattr(ollama, "URL", "http://127.0.0.1:9")
    page = open_page("Ask Finny!")
    page.chat_input[0].set_value("What do people say about Corvane?").run()
    assert not page.exception
    assert "not running" in page.error[0].value
    # Code writes this query, so it needs no model.
    page.chat_input[0].set_value("Which brand is the cheapest?").run()
    assert not page.exception
    assert len(page.error) == 1  # Still only the one from before.
    assert "price_index" in page.code[0].value


@pytest.mark.assistant
def test_a_conversation_on_the_page():
    page = open_page("Ask Finny!")
    page.button[2].click().run()
    assert not page.exception
    assert [box.label for box in page.expander] == ["How I got this", "The 6 closest reviews"]
    assert "SELECT" in page.code[0].value
    page.chat_input[0].set_value("What about Tindrel?").run()
    assert not page.exception
    assert len(page.code) == 2  # The first answer is still there.
    assert "'Tindrel'" in page.code[1].value
    page.chat_input[0].set_value("Which brand is the cheapest?").run()
    page.chat_input[0].set_value("what about others").run()
    assert not page.exception
    assert "OFFSET 1" in page.code[3].value
    page.chat_input[0].set_value("how is canada performing").run()
    page.chat_input[0].set_value("compare it with india").run()
    assert not page.exception
    assert set(page.dataframe[-1].value["country"]) == {"Canada", "India"}
    page.chat_input[0].set_value("how has canada performed last year").run()
    page.chat_input[0].set_value("compare it with this year").run()
    assert not page.exception
    assert "revenue_last_year, revenue," in page.code[-1].value
    page.chat_input[0].set_value("what is the market share of corvane shampoo globally").run()
    page.chat_input[0].set_value("how is it in india").run()
    assert not page.exception
    for name in ("Corvane", "Shampoo", "India", "market_share"):
        assert name in page.code[-1].value
    months = "how did all brands perform last 3 months compared to the 3 months prior to that"
    page.chat_input[0].set_value(months).run()
    assert not page.exception
    assert len(page.dataframe[-1].value) == 12
    page.chat_input[0].set_value("how did morrowfen perform in india in july 2026").run()
    page.chat_input[0].set_value("market share").run()
    assert not page.exception
    for name in ("Morrowfen", "India", "2026-07-01", "market_share"):
        assert name in page.code[-1].value
    page.chat_input[0].set_value("how is Elmsworth doing").run()
    page.chat_input[0].set_value("with respect to market share and revenue growth").run()
    assert not page.exception
    for name in ("Elmsworth", "market_share", "revenue_growth"):
        assert name in page.code[-1].value
    page.chat_input[0].set_value("Which brands are losing market share?").run()
    assert not page.exception
    assert (page.dataframe[-1].value["share_change_points"] < 0).all()
    page.chat_input[0].set_value("how has Juniper Vale been performing country wise").run()
    assert not page.exception
    assert len(page.dataframe[-1].value) == 16
    for name in ("country", "revenue", "units", "market_share", "rating", "return_rate"):
        assert name in page.dataframe[-1].value
    page.sidebar.button[0].click().run()
    assert not page.code
