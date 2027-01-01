"""The assistant. The marked tests need Postgres, or Postgres and the models."""

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
import yaml

pytest.importorskip("psycopg")

from finny.assistant import answer, measures, reviews, score, sql  # noqa: E402

FOLDER = Path(__file__).parent.parent / "assistant"
NAMES = answer.Names(
    ["Corvane", "Tindrel"],
    ["Body wash", "Shampoo"],
    {"Corvane Repair Shampoo 400ml": ("P00001", "Corvane", "Shampoo")},
    {"United States": "country", "Germany": "country", "North Europe": "region"},
)


def questions(name):
    return [entry["question"] for entry in yaml.safe_load((FOLDER / name).read_text("utf-8"))]


def test_the_exam_is_not_given_away():
    exam = {q.lower() for q in questions("questions.yml")}
    assert len(exam) == 30
    assert not exam & {q.lower() for q in questions("practice.yml")}
    assert not exam & {e.question.lower() for e in answer.examples()}


def test_a_query_is_taken_out_of_the_reply():
    assert sql.clean("Here it is:\n```sql\nSELECT 1;\n```\nDone.") == "SELECT 1"
    assert sql.clean("SELECT a FROM t ORDER BY a desc LIMIT 1;").endswith("DESC NULLS LAST LIMIT 1")


def test_valid_but_wrong_queries_are_noticed():
    ask = "Which brands gained share?"
    assert "LIMIT" in sql.check(ask, "SELECT brand FROM t LIMIT 1", [])
    assert "Tindrel" in sql.check(ask, "SELECT 1 FROM t WHERE brand = 'Tindrel'", ["Tindrel"])
    assert sql.check("Which brand is best?", "SELECT brand FROM t LIMIT 1", []) is None
    whole = "SELECT market_share FROM t WHERE brand = 'Corvane'"
    assert "Shampoo" in sql.check("Share of Corvane shampoo?", whole, [], ["Corvane", "Shampoo"])
    assert sql.check("Share of Corvane?", whole, [], ["Corvane"]) is None
    for ask in ("what brands were doing bad in india", "List the brands", "What countries grew?"):
        assert "LIMIT" in sql.check(ask, "SELECT brand FROM t LIMIT 1", [])
    for ask in ("What brand is best?", "Which brand sells in the most countries?"):
        assert sql.check(ask, "SELECT brand FROM t LIMIT 1", []) is None


def test_names_are_found_in_a_question():
    about = answer.mentioned("Is corvane good for shampoos?", NAMES)
    assert (about.brand, about.category) == ("Corvane", "Shampoo")
    product = answer.mentioned("Sales of Corvane Repair Shampoo 400ml?", NAMES)
    assert product.product_id == "P00001"
    assert answer.masked("Is Corvane shampoo good?", NAMES) == "Is the brand category good?"


def test_places_are_found_under_other_names():
    def place(text):
        about = answer.mentioned(answer.with_full_places(text), NAMES)
        return about.country or about.region

    assert place("Sales in the US?") == place("How is the USA doing?") == "United States"
    assert place("Who leads in northern europe?") == "North Europe"
    assert place("Can you tell us which brand is best?") is None
    assert answer.with_full_places("Korea or South Korea") == "South Korea or South Korea"
    assert answer.masked("Is Corvane big in Germany?", NAMES) == "Is the brand big in the country?"


def test_a_question_is_split_where_a_new_one_starts():
    assert answer.parts("What is its share, and what do people say?") == [
        "What is its share?",
        "what do people say?",
    ]
    assert len(answer.parts("How do shampoo and body wash compare?")) == 1
    assert answer.opinion("what do they dislike", "any") == "negative"
    assert answer.opinion("what do they love or hate", "any") == "any"


def test_a_short_follow_up_reuses_the_question_before_it():
    earlier = "What do people dislike about Corvane shampoo?"
    follow = answer.follow_up
    assert follow("What about Tindrel?", earlier, NAMES) == earlier.replace("Corvane", "Tindrel")
    assert follow("and body wash?", earlier, NAMES) == earlier.replace("shampoo", "Body wash")
    sales = "Which brand is the biggest in Germany?"
    assert (
        follow("and North Europe?", sales, NAMES) == "Which brand is the biggest in North Europe?"
    )
    assert follow("What about Tindrel?", None, NAMES) == "What about Tindrel?"
    assert follow("Which brand is best?", earlier, NAMES) == "Which brand is best?"


def test_a_follow_up_can_add_a_place_or_category():
    follow = answer.follow_up
    best = "which shampoo is best selling"
    assert follow("What about Germany?", best, NAMES) == f"{best} in Germany?"
    assert (
        follow("and shampoo?", "Which brand is best?", NAMES) == "Which brand is best in Shampoo?"
    )
    for earlier in ("Which country is best?", "What is its share, and what do people say?"):
        assert follow("What about Germany?", earlier, NAMES) == "What about Germany?"


def test_it_keeps_the_subject_of_the_question_before():
    follow = answer.follow_up
    share = "what is the market share of corvane shampoo globally"
    local = "what is the market share of corvane shampoo in Germany?"
    for text in ("how is it in germany", "in Germany?", "and what about in germany?"):
        assert follow(text, share, NAMES) == local
    assert follow("how is it in the US", local, NAMES) == local.replace("Germany", "United States")
    assert follow("and globally?", local, NAMES) == "what is the market share of corvane shampoo?"
    assert follow("how is it doing in germany", share, NAMES) == local
    for text in ("how is Tindrel doing", "how is Germany doing?"):
        assert follow(text, local, NAMES) == text
    # These ask something of their own.
    for text in ("what is its rating in germany", "Which brand is biggest in Germany?"):
        assert follow(text, share, NAMES) == text

    def after(earlier, text, row=()):
        figures = sql.Answer("", [], [row] if row else [])
        return answer.with_subject(text, answer.Reply(earlier, figures), NAMES)

    assert after(share, "what is its rating") == "what is Corvane's rating"
    assert after("Which brand is best?", "why do people like it?", ("Tindrel", 1)) == (
        "why do people like Tindrel?"
    )
    assert after("Which brand leads in Germany?", "what is its rating", ("Tindrel", 1)) == (
        "what is Tindrel's rating"
    )
    product = "Corvane Repair Shampoo 400ml"
    assert after("Which product is best?", "how much did it grow", (product, 1)) == (
        f"how much did {product} grow"
    )
    assert after("Sales in Germany?", "what is its biggest brand") == (
        "what is Germany's biggest brand"
    )
    assert after(share, "Is Tindrel better than it?") == "Is Tindrel better than it?"


def test_it_is_compared_with_what_came_before():
    def after(earlier, text, row=()):
        figures = sql.Answer("", [], [row] if row else [])
        return answer.compared(text, answer.Reply(earlier, figures), NAMES)

    germany = "how is germany performing"
    assert after(germany, "compare it with the US") == "Compare Germany and United States"
    best = "Which country is growing the fastest?"
    assert after(best, "compare with Germany", ("United States", 1)) == (
        "Compare United States and Germany"
    )
    # A comparison is of whole countries, so a question about shampoo is asked again instead.
    shampoo = "Which brand sells the most shampoo in Germany?"
    assert after(shampoo, "compare it with the US") == shampoo.replace("Germany", "United States")
    assert after(germany, "compare it with Tindrel") is None
    assert after(germany, "What about the US?") is None


def test_the_last_months_are_compared_with_the_months_before(monkeypatch):
    def run(query):
        return sql.Answer(query, [], [(date(2025, 1, 1),)] if "min(" in query else [])

    monkeypatch.setattr(sql, "run", run)
    today = date(2026, 10, 7)

    def ask(text, today=today):
        return answer._months(text, NAMES, today)

    asked = "how did all brands perform last 3 months compared to the 3 months prior to that"
    reply = ask(asked)
    # October has only begun, so it must not be compared with whole months.
    assert reply.note.startswith("July to September 2026 compared with April to June 2026.")
    assert "October isn't over" in reply.note
    query = reply.figures.query
    assert "'2026-07-01' AND period_start < '2026-10-01'" in query and "GROUP BY brand" in query
    assert ask(asked, date(2026, 10, 31)).note == (
        "August to October 2026 compared with May to July 2026."
    )
    assert ask("How did Corvane do last month vs the month before?").note.startswith(
        "September 2026 compared with August 2026."
    )
    assert ask("Compare the last two months with the same months last year").note.startswith(
        "August to September 2026 compared with August to September 2025."
    )
    assert ask("Compare last quarter with the one before", date(2026, 11, 5)).note == (
        "July to September 2026 compared with April to June 2026."
    )
    assert ask("How did brands do in the last 6 months compared with before?").note.startswith(
        "April to September 2026 compared with October 2025 to March 2026."
    )
    assert "too far back" in ask("Compare brands in the last 12 months with before").message
    assert ask("How did products perform in the last 3 months?").message
    local = ask("How did brands in Germany perform in the last 3 months?").figures.query
    assert "FROM mart_country_months" in local and "country IN ('Germany')" in local
    assert "sum(units)" in ask("How many units were sold in the last 3 months?").figures.query
    worst = ask("which brands did badly in the last 3 months").figures.query
    assert worst.endswith("ORDER BY revenue_change ASC NULLS LAST")
    best = ask("which brand sold best last month").figures.query
    assert best.endswith("ORDER BY revenue DESC NULLS LAST")
    assert "real date" in sql.check("Reviews?", "SELECT 1 FROM t WHERE a > NOW()", [])
    lost = ask("which brands are losing market share in the last 3 months").figures.query
    assert "WHERE share_change_points < 0" in lost
    assert "listed" not in ask("which brands lost the most units last month").figures.query
    assert ask("What do reviews of the last 3 months say?") is None
    assert ask("Which prices changed last month?") is None
    assert ask("Which brand is growing the fastest?") is None
    assert "dates" in sql.check("Units in the last 3 months?", "SELECT sum(units) FROM t", [])
    launched = "SELECT sum(units) FROM t WHERE launch_date > '2026-07-01'"
    assert "dates" in sql.check("Units in the last 3 months?", launched, [])
    assert sql.check("Units launched in the last 3 months?", launched, []) is None

    follow = answer.follow_up
    assert follow("what about the last 3 months?", "how did corvane perform", NAMES) == (
        "how did corvane perform in the last 3 months?"
    )


def test_named_months_are_compared(monkeypatch):
    def run(query):
        return sql.Answer(query, [], [(date(2025, 1, 1),)] if "min(" in query else [])

    monkeypatch.setattr(sql, "run", run)

    def ask(text):
        return answer._months(text, NAMES, date(2026, 10, 7))

    asked = "how did corvane perform in germany in july 2026 compared to june 2026"
    reply = ask(asked)
    assert reply.note == "July 2026 compared with June 2026."
    query = reply.figures.query
    assert "brand IN ('Corvane')" in query and "country IN ('Germany')" in query
    for figure in ("revenue_change", "units_change", "market_share"):
        assert figure in query
    share = ask(f"{asked} for market share").figures.query
    # The other brands are needed for the total, so only the end of the query picks the brand.
    inner, outer = share.split("AS shares")
    assert "Corvane" not in inner and "Corvane" in outer and "country IN ('Germany')" in inner
    assert ask("June vs July for Corvane").note == "July 2026 compared with June 2026."
    assert ask("Corvane in Germany in December?").note.startswith("December 2025 compared with Nov")
    assert ask("Corvane in Germany in July 2026 vs last year").note == (
        "July 2026 compared with July 2025."
    )
    assert "fair" in ask("Compare October and September for Corvane").note
    assert "data ends" in ask("Compare December 2026 and July 2026 for Corvane").message
    assert "two months" in ask("Compare May 2026, June and July for Corvane").message
    assert ask("What may Corvane do in Germany?") is None
    assert ask("What was Corvane's share of shampoo in March 2026?") is None


def test_a_measure_alone_is_about_the_question_before():
    def after(earlier, text, row=()):
        figures = sql.Answer("", [], [row] if row else [])
        return answer.with_measure(text, answer.Reply(earlier, figures), NAMES)

    asked = "how did corvane perform in germany in july 2026 compared to june 2026"
    assert after(asked, "market share") == f"{asked} for market share"
    assert after(f"{asked} for market share", "and units?") == f"{asked} for units"
    assert after("How is Corvane doing in Germany?", "revenue growth") == (
        "What is the revenue growth of Corvane in Germany?"
    )
    assert after("How is Corvane doing in Germany?", "market share") == (
        "What is the market share of Corvane in Germany?"
    )
    assert after("Which brand is best?", "what about its rating", ("Tindrel", 1)) == (
        "What is the rating of Tindrel?"
    )
    assert after("How is Germany doing?", "Which brand is best?") is None


def test_a_follow_up_about_figures_can_be_said_in_any_way():
    def after(earlier, text, row=()):
        figures = sql.Answer("", [], [row] if row else [])
        return answer.with_measure(text, answer.Reply(earlier, figures), NAMES)

    both = "What is the market share and revenue growth of Corvane?"
    for text in (
        "with respect to market share and revenue growth",
        "in terms of market share and growth",
        "I meant the market share and also the revenue growth",
        "can you show me its market share and revenue growth please",
    ):
        assert after("how is Corvane doing", text) == both
    assert after("how is Corvane doing", "market share in Germany?") == (
        "What is the market share of Corvane in Germany?"
    )
    product = "Corvane Repair Shampoo 400ml"
    assert after("Which product sold most?", "revenue growth", (product, 9)) == (
        f"What is the revenue growth of {product}?"
    )
    for text in ("Which brand has the best rating?", "Total revenue?", "Tindrel's market share?"):
        assert after("how is Corvane doing", text) is None


def test_an_answer_can_be_broken_down():
    def after(earlier, text):
        return answer.with_breakdown(text, answer.Reply(earlier), NAMES)

    assert after("how is shampoo doing", "break it down by brand") == (
        "How is each brand Shampoo doing?"
    )
    assert after("What is the revenue of Corvane in Germany?", "and per country?") == (
        "What is the revenue of Corvane by country?"
    )
    assert after("how is shampoo doing", "Which sells most by country?") is None


def test_figures_of_a_name_need_no_model(monkeypatch):
    monkeypatch.setattr(sql, "run", lambda query: sql.Answer(query))

    def ask(text):
        reply = answer._look_up(text, NAMES)
        return reply and (reply.message or reply.figures.query)

    for figure in measures.KPIS:
        assert figure in ask("how is Corvane doing")
    query = ask("What is the market share and revenue growth of Corvane?")
    assert query.startswith("SELECT brand, market_share, share_change_points, revenue_growth FROM")
    # Its total needs the other brands, so only the end of the query picks this one.
    inner, outer = ask("market share of Corvane in Germany").split("AS sales")
    assert "Corvane" not in inner and "Corvane" in outer and "'Germany'" in inner
    assert "mart_product_yoy" in ask("Revenue growth of Corvane Repair Shampoo 400ml?")
    assert "AS rating" in ask("rating of Corvane in Germany")
    assert ask("price level of Corvane in Germany") == (
        "I don't have the price level of Corvane in Germany."
    )
    assert "of what?" in ask("with respect to market share")
    assert "top_brand FROM mart_country_scorecard" in ask("What is the top brand in Germany?")
    by_country = ask("How is Corvane Shampoo by country doing?")
    assert "GROUP BY country, brand" in by_country and "category IN ('Shampoo')" in by_country
    # "How is it doing" asks for every figure, in whatever way the countries are asked for.
    for text in (
        "how has Corvane been performing country wise",
        "how is Corvane doing countrywise",
        "how is Corvane performing across all countries",
        "how is Corvane doing in each country",
        "how is Corvane doing per country",
    ):
        query = ask(answer.with_full_places(text))
        assert query.startswith("SELECT country, revenue,") and "brand IN ('Corvane')" in query
        for figure in measures.KPIS:
            assert f"{figure}" in query.split("FROM (")[0], (text, figure)
    assert "GROUP BY category, brand" in ask("how is Corvane doing by category")
    assert "GROUP BY category\n" in ask("how is Germany doing by category")
    for text in (
        "Corvane's rating last year",
        "Corvane's revenue in 2025",
        "Which brand has the best rating in Germany?",
        "How is Corvane doing compared with Tindrel?",
        "What do people think of Corvane?",
    ):
        assert ask(text) is None, text


def test_only_those_that_fell_or_rose_are_listed(monkeypatch):
    monkeypatch.setattr(sql, "run", lambda query: sql.Answer(query, [], [("Corvane", 1)]))

    def ask(text):
        reply = answer._risen_or_fallen(text, NAMES)
        return reply and reply.figures.query

    query = ask("Which brands are losing market share?")
    assert "market_share, share_change_points" in query
    assert "WHERE share_change_points < 0" in query
    assert "WHERE share_change_points > 0" in ask("what brands gained market share this year")
    local = ask("Which brands are losing shampoo share in Germany compared to last year?")
    assert "'Shampoo'" in local and "'Germany'" in local and "share_change_points < 0" in local
    assert "WHERE revenue_growth < 0" in ask("list the brands losing sales in Germany")
    countries = ask("Which countries is Corvane losing share in?")
    assert "SELECT country, " in countries and "brand IN ('Corvane')" in countries
    for text in (
        "Which brand lost the most market share?",
        "Which brands grew by more than 10%?",
        "Which brands are losing customers?",
        "Which countries are losing market share?",
    ):
        assert ask(text) is None, text
    monkeypatch.setattr(sql, "run", sql.Answer)
    assert answer._risen_or_fallen("Which brands lost revenue in Germany?", NAMES).message == (
        "None. No brand has a lower revenue than last year in Germany."
    )


def test_two_names_are_put_side_by_side(monkeypatch):
    monkeypatch.setattr(sql, "run", lambda query: sql.Answer(query))
    query = answer._comparison("Tindrel vs Corvane", NAMES).query
    assert "FROM mart_brand_scorecard WHERE brand IN ('Tindrel', 'Corvane')" in query
    for text in (
        "Compare Tindrel's rating with last year",
        "Compare Tindrel and Corvane in shampoo",
        "Compare what people say about Tindrel and Corvane",
        "Compare products in Germany and the United States",
        "Tindrel and Corvane",
    ):
        assert answer._comparison(text, NAMES) is None


def test_it_is_compared_with_another_year(monkeypatch):
    monkeypatch.setattr(sql, "run", lambda query: sql.Answer(query))

    def after(earlier, text, row=()):
        figures = sql.Answer("", [], [row] if row else [])
        return answer.compared(text, answer.Reply(earlier, figures), NAMES)

    both = "Compare Germany this year with last year"
    for text in (
        "compare it with this year",
        "how does that compare to last year?",
        "vs last year",
    ):
        assert after("how has germany performed last year", text) == both
    assert after("Which country is best?", "compare it with last year", ("Germany", 1)) == both
    assert after("How much shampoo was sold last year?", "compare it with this year") == (
        "How much shampoo was sold this year?"
    )
    for text in (both, "compare Germany with last year"):
        query = answer._comparison(text, NAMES).query
        assert "revenue_last_year, revenue," in query and "('Germany')" in query
    # One figure is asked for, so the model looks it up.
    assert answer._comparison("Compare Tindrel's return rate with last year.", NAMES) is None

    follow = answer.follow_up
    assert follow("what about this year?", "Sales in Germany last year?", NAMES) == (
        "Sales in Germany this year?"
    )
    assert (
        follow("and last year", "Which brand is best?", NAMES) == "Which brand is best last year?"
    )


def test_the_others_continue_the_list(monkeypatch):
    monkeypatch.setattr(sql, "run", lambda query: sql.Answer(query, ["brand"], [("Tindrel",)]))

    def after(query, text="what about others", rows=1):
        figures = sql.Answer(query, ["brand"], [("Corvane",)] * rows)
        return answer.others(text, answer.Reply("Which?", figures))

    top = "SELECT brand FROM t ORDER BY units DESC NULLS LAST LIMIT 1"
    for text in ("What about others?", "and the rest", "show more", "who else?", "other brands"):
        assert after(top, text).figures.query.endswith("LAST LIMIT 10 OFFSET 1")
    again = after(top).figures.query
    assert after(again).figures.query.endswith("LIMIT 10 OFFSET 11")
    one = after("SELECT rating FROM mart_brand_scorecard WHERE brand = 'Corvane'").figures.query
    assert one.startswith("SELECT brand, rating") and "brand <> 'Corvane'" in one
    assert after("SELECT sum(units) FROM t").message == answer.NO_LIST
    assert "whole list" in after("SELECT brand FROM t", rows=5).message
    assert after(top, "What about Tindrel?") is None
    assert answer.others("what about others", None) is None


def test_one_is_picked_from_the_list_before(monkeypatch):
    monkeypatch.setattr(sql, "run", lambda query: sql.Answer(query, ["product_name"], [("B",)]))
    shown = sql.Answer("", ["product_name"], [("A",), ("B",)])
    products = answer.Reply("what shampoos do we have", figures=shown)
    best = answer.from_list("which is performing best", products, NAMES)
    assert "product_name IN ('A', 'B')" in best.figures.query
    assert "ORDER BY revenue_growth DESC LIMIT 1" in best.figures.query
    worst = answer.from_list("and which is the worst?", best, NAMES)
    assert "product_name IN ('A', 'B')" in worst.figures.query  # Still the whole list.
    assert "ORDER BY revenue_growth ASC LIMIT 1" in worst.figures.query
    sells = answer.from_list("which one sells the most", products, NAMES)
    assert "ORDER BY revenue DESC LIMIT 1" in sells.figures.query

    shown = sql.Answer("", ["brand", "revenue"], [("Corvane", 1), ("Tindrel", 2)])
    brands = answer.Reply("Which brands are growing in Germany?", figures=shown)
    query = answer.from_list("which has the best return rate", brands, NAMES).figures.query
    assert "country IN ('Germany')" in query and "brand IN ('Corvane', 'Tindrel')" in query
    assert "ORDER BY return_rate ASC" in query  # Few returns are good.


@pytest.mark.parametrize(
    "question",
    ["which brand is the best", "which is growing in Germany", "how is it doing", "which is it"],
)
def test_other_questions_after_a_list_stay_as_they_are(question):
    shown = sql.Answer("", ["product_name"], [("A",), ("B",)])
    assert not answer.from_list(question, answer.Reply("list them", figures=shown), NAMES)
    assert not answer.from_list("which is the best", None, NAMES)


def test_it_is_put_next_to_the_others(monkeypatch):
    monkeypatch.setattr(sql, "run", lambda query: sql.Answer(query, ["x"], [("B",)]))
    query = "SELECT product_name, units FROM mart_product_yoy ORDER BY units DESC LIMIT 1"
    best = answer.Reply("most sold product", figures=sql.Answer(query, ["x"], [("B", 1)]))
    for question in (
        "compare it with the others",
        "how does it compare to the rest?",
        "Compare this with other products",
    ):
        reply = answer.against_others(question, best, NAMES)
        assert reply.figures.query == query.replace("LIMIT 1", "LIMIT 20"), question

    one = answer.Reply("How is Corvane doing in Germany?", figures=sql.Answer("", ["x"], [("B",)]))
    query = answer.against_others("compare it with its competitors", one, NAMES).figures.query
    assert "country IN ('Germany')" in query and "Corvane" not in query
    product = "Corvane Repair Shampoo 400ml"
    query = answer.against_others(f"compare {product} with the others", None, NAMES).figures.query
    assert f"(product_name = '{product}') DESC" in query and "category = 'Shampoo'" in query
    assert answer.against_others("compare it with the others", None, NAMES).message
    assert not answer.against_others("compare it with Tindrel", best, NAMES)
    assert not answer.against_others("compare it with last year", best, NAMES)


def test_we_are_the_brands_of_the_company(monkeypatch):
    monkeypatch.setattr(sql, "run", lambda query: sql.Answer(query))
    ours = ["Corvane", "Tindrel"]
    for question in ("what shampoos do we have", "list our shampoos", "Which shampoo do we sell?"):
        query = answer.our_list(question, ours, NAMES).figures.query
        assert "brand IN ('Corvane', 'Tindrel') AND category IN ('Shampoo')" in query, question
    assert (
        "FROM mart_brand_scorecard"
        in answer.our_list("what are our brands", ours, NAMES).figures.query
    )
    assert not answer.our_list("what shampoos are there", ours, NAMES)
    assert not answer.our_list("what problems do we have", ours, NAMES)
    assert answer.with_our_brands("how are we doing", ours, NAMES) == (
        "how are Corvane and Tindrel doing"
    )
    assert answer.with_our_brands("how much did we sell in Germany", ours, NAMES) == (
        "what is the revenue of Corvane and Tindrel in Germany"
    )
    for question in ("how is Corvane doing in the US", "what do we know about Corvane"):
        assert answer.with_our_brands(question, ours, NAMES) == question


def test_small_talk_is_not_a_question():
    for text in ("hellow", "Hello!", "hi there", "hey"):
        assert answer.answer(text).message.startswith("Hello!")
    assert "welcome" in answer.answer("Thanks!").message
    assert answer.answer("hi Finny").message.startswith("Hello! I'm Finny")
    assert answer.answer("Who are you?").message.startswith("I'm Finny")
    assert answer.small_talk("Which brand is best?") == ""


@pytest.mark.parametrize(
    "text",
    [
        "what type of questions can you answer",
        "What kinds of questions can I ask you?",
        "What are the questions you can answer?",
        "What can you help me with?",
        "How can you help?",
        "help",
    ],
)
def test_asking_for_help_is_answered(text):
    assert answer.answer(text).message == answer.CAN_DO


def test_market_questions_are_not_taken_for_small_talk():
    for name in ("questions.yml", "practice.yml"):
        for entry in yaml.safe_load((FOLDER / name).read_text(encoding="utf-8")):
            assert answer.small_talk(entry["question"]) == ""


@pytest.mark.parametrize(
    ("question", "reason"),
    [
        ("Which US state sells the most?", "not to states"),
        ("Which retailer sells the most?", "don't compare retailers"),
        ("Which brand makes the most profit?", "no costs"),
        ("Which age group buys the most sunscreen?", "who the buyers are"),
        ("What will sales be next year?", "predict"),
    ],
)
def test_it_says_what_the_data_does_not_hold(question, reason):
    assert reason in answer.answer(question).message


def test_questions_the_data_can_answer_are_not_refused():
    for question in questions("questions.yml") + questions("practice.yml"):
        assert not answer.missing(question), question
    for example in answer.examples():
        assert not answer.missing(example.question), example.question


def test_a_summary_keeps_only_statements_with_a_real_review():
    texts = ["It leaks everywhere.", "The smell is harsh.", "Harsh scent."]
    statements = [
        {"text": "The bottle leaks.", "reviews": [1, 2]},
        {"text": "It has a harsh smell", "reviews": [3, 2, 2]},
        {"text": "It burns", "reviews": [1, 9]},
        {"text": "Everyone hates it", "reviews": []},
        {"text": "Not harsh", "reviews": [2]},
    ]
    assert answer.checked(statements, texts) == "The bottle leaks [1]. It has a harsh smell [2][3]."


def test_marking():
    right = [("Corvane", Decimal("0.13"))]
    assert score.rows_match([("Corvane", 13.0, "extra")], right, every=True)
    assert not score.rows_match([("Corvane", 14.0)], right, every=False)
    assert not score.rows_match([("Tindrel", 0.13), ("Corvane", 0.13)], right, every=False)
    assert not score.rows_match([("Corvane", 0.13), ("Tindrel", 0.1)], right, every=True)


@pytest.mark.reports
@pytest.mark.parametrize(
    "query",
    [
        "DELETE FROM marts.mart_brand_share",
        "SELECT 1; DROP TABLE marts.mart_brand_share",
        "WITH gone AS (DELETE FROM marts.mart_brand_share RETURNING *) SELECT * FROM gone",
        "SELECT * FROM lake.sales_line",
        "SELECT * FROM core.fct_sales",
        "SELECT pg_read_file('/etc/passwd')",
        "SELECT pg_sleep(30)",
        "COPY marts.mart_brand_share TO PROGRAM 'id'",
    ],
)
def test_a_harmful_query_is_refused(query):
    answer = sql.run(query)
    assert answer.error
    assert not answer.rows


@pytest.mark.reports
def test_a_good_query_runs_and_long_answers_are_cut():
    assert len(sql.run("SELECT brand FROM mart_brand_scorecard").rows) == 12
    assert len(sql.run("SELECT * FROM mart_price_impact").rows) == sql.MAX_ROWS


@pytest.mark.reports
def test_the_model_is_told_about_every_table_in_the_examples():
    _, known, _ = answer.load()
    for example in answer.examples():
        if example.source == "figures":
            assert sql.run(example.query).error is None, example.query
            assert example.kind in known


def test_they_are_everything_in_the_list(monkeypatch):
    monkeypatch.setattr(sql, "run", lambda query: sql.Answer(query, rows=[(1,)]))

    def listed(question, column, *found):
        figures = sql.Answer("", columns=[column], rows=[(name,) for name in found])
        return answer.Reply(question, figures=figures)

    products = listed("list the shampoos", "product_name", "Shampoo A", "Shampoo B")
    reply = answer.whole_list("how are they performing globally", products, NAMES)
    assert reply.question == "How are these 2 products doing?"
    assert "product_name IN ('Shampoo A', 'Shampoo B')" in reply.figures.query
    assert "units_growth" in reply.figures.query
    reply = answer.whole_list("how are they doing in Germany", products, NAMES)
    assert "can't split" in reply.message and not reply.figures

    brands = listed("Which shampoo brands grew in Germany?", "brand", "Corvane", "Tindrel")
    reply = answer.whole_list("how are they doing", brands, NAMES)
    assert reply.question == "How are these 2 Shampoo brands doing in Germany?"
    assert "country IN ('Germany')" in reply.figures.query
    query = answer.whole_list("and how are they doing globally?", brands, NAMES).figures.query
    assert "Germany" not in query and "Shampoo" in query
    assert "rating" in answer.whole_list("what are their ratings", brands, NAMES).figures.query
    for question in ("what do people say about them", "how did they do last month", "list more"):
        assert answer.whole_list(question, brands, NAMES) is None
    sorts = listed("what categories are there", "category", "Body wash", "Shampoo")
    reply = answer.whole_list("how are they doing in Germany", sorts, NAMES)
    assert reply.question == "How are these 2 categories doing in Germany?"
    assert "category IN ('Body wash', 'Shampoo')" in reply.figures.query
    best = answer.from_list("which is performing best", sorts, NAMES)
    assert "category IN ('Body wash', 'Shampoo')" in best.figures.query
    one = listed("best brand", "brand", "Corvane")
    assert answer.whole_list("how are they doing", one, NAMES) is None


@pytest.mark.assistant
def test_a_question_gets_figures_and_reviews():
    reply = answer.answer("How much market share did Avelisse lose, and what do people dislike?")
    assert reply.figures.rows and not reply.figures.error
    assert reply.found.reviews
    assert {r["brand"] for r in reply.found.reviews} == {"Avelisse"}
    assert all(r["rating"] <= 2 for r in reply.found.reviews)


@pytest.mark.assistant
def test_places_get_figures_and_reviews_of_their_own():
    reply = answer.answer("which countries is performing better")
    assert "country_scorecard" in reply.figures.query and reply.figures.rows
    reply = answer.answer("What do people in the UK complain about?")
    assert {r["country"] for r in reply.found.reviews} == {"United Kingdom"}
    assert "can't split" in answer.answer("Which product sells best in Germany?").message


@pytest.mark.assistant
def test_doing_badly_is_about_growth_and_not_size():
    figures = answer.answer("what brands were doing bad in india").figures
    assert len(figures.rows) > 1 and "revenue_growth" in figures.columns
    growth = [row[figures.columns.index("revenue_growth")] for row in figures.rows]
    assert growth == sorted(growth)


@pytest.mark.assistant
def test_a_measure_of_nothing_is_asked_back():
    reply = answer.answer("revenue growth")
    assert "revenue growth of what?" in reply.message and not reply.figures


@pytest.mark.assistant
def test_reviews_are_found_by_meaning():
    found = reviews.search("the bottle leaks", reviews.Filter(stars="low"))
    assert all("packaging" in r["themes"] for r in found.reviews[:4])


@pytest.mark.assistant
@pytest.mark.parametrize("text", ["tell me a joke", "what is the weather today?", "asdfgh"])
def test_an_unrelated_message_gets_no_made_up_answer(text):
    reply = answer.answer(text)
    assert reply.message.startswith("Sorry")
    assert not reply.figures and not reply.found
