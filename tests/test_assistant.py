"""The assistant. The marked tests need Postgres, or Postgres and the models."""

from decimal import Decimal
from pathlib import Path

import pytest
import yaml

pytest.importorskip("psycopg")

from finny.assistant import answer, reviews, score, sql  # noqa: E402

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


def test_small_talk_is_not_a_question():
    for text in ("hellow", "Hello!", "hi there", "hey"):
        assert answer.answer(text).message.startswith("Hello!")
    assert "welcome" in answer.answer("Thanks!").message
    assert answer.small_talk("Which brand is best?") == ""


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
def test_reviews_are_found_by_meaning():
    found = reviews.search("the bottle leaks", reviews.Filter(stars="low"))
    assert all("packaging" in r["themes"] for r in found.reviews[:4])


@pytest.mark.assistant
@pytest.mark.parametrize("text", ["tell me a joke", "what is the weather today?", "asdfgh"])
def test_an_unrelated_message_gets_no_made_up_answer(text):
    reply = answer.answer(text)
    assert reply.message.startswith("Sorry")
    assert not reply.figures and not reply.found
