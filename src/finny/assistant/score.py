"""Mark the assistant's answers to questions whose right answers are known."""

from __future__ import annotations

import time
from decimal import Decimal
from pathlib import Path

import psycopg
import yaml

from finny.assistant import answer, ollama, reviews


def _same(expected, given) -> bool:
    if isinstance(expected, (int, float, Decimal)) and not isinstance(expected, bool):
        if not isinstance(given, (int, float, Decimal)) or isinstance(given, bool):
            return False
        expected, given = float(expected), float(given)
        # A share may be given as 0.13 or as 13, and figures may be rounded.
        return any(
            abs(expected * scale - given) <= max(abs(expected * scale) * 0.005, 1e-9)
            for scale in (1, 100)
        )
    return expected == given


def _holds(row: tuple, expected: tuple) -> bool:
    """Every expected value must be in the row. Extra columns are fine."""
    left = list(row)
    for value in expected:
        match = next((i for i, given in enumerate(left) if _same(value, given)), None)
        if match is None:
            return False
        left.pop(match)
    return True


def rows_match(given: list[tuple], expected: list[tuple], every: bool) -> bool:
    if len(given) < len(expected) or (every and len(given) != len(expected)):
        return False
    left = given[: len(expected)]
    for row in expected:
        match = next((i for i, other in enumerate(left) if _holds(other, row)), None)
        if match is None:
            return False
        left.pop(match)
    return bool(expected)


def reviews_match(found: list[dict], expected: dict) -> bool:
    """At least four of the first five reviews must be about the right thing."""
    low, high = reviews.STARS[expected.get("stars", "any")]
    good = [
        all(
            review[name] == expected[name]
            for name in ("brand", "category", "country")
            if name in expected
        )
        and low <= review["rating"] <= high
        and ("theme" not in expected or expected["theme"] in review["themes"])
        for review in found[:5]
    ]
    return sum(good) >= 4


def mark(entry: dict, reply: answer.Reply, db: psycopg.Connection) -> list[str]:
    """What is wrong with the answer. An empty list means it is right."""
    wrong = []
    needs = {"figures": "sql" in entry, "reviews": "reviews" in entry}
    if needs["figures"]:
        queries = entry["sql"] if isinstance(entry["sql"], list) else [entry["sql"]]
        given = reply.figures.rows if reply.figures else []
        right = [db.execute(query).fetchall() for query in queries]
        if not reply.figures:
            wrong.append("no query")
        elif reply.figures.error:
            wrong.append("query failed")
        elif not any(rows_match(given, rows, entry.get("rows") == "all") for rows in right):
            wrong.append("wrong figures")
    if needs["reviews"]:
        if not reply.found:
            wrong.append("no reviews")
        elif not reviews_match(reply.found.reviews, entry["reviews"]):
            wrong.append("wrong reviews")
    return wrong


def run(path: Path, output: Path | None = None) -> int:
    entries = yaml.safe_load(path.read_text("utf-8"))
    answer.load()
    totals: dict[str, list[int]] = {}
    lines, seconds = [], []
    with psycopg.connect(reviews.READER) as db:
        for number, entry in enumerate(entries, 1):
            began = time.monotonic()
            reply = answer.answer(entry["question"])
            seconds.append(time.monotonic() - began)
            wrong = mark(entry, reply, db)
            kind = " and ".join(k for k in ("sql", "reviews") if k in entry)
            count = totals.setdefault(kind, [0, 0])
            count[0] += not wrong
            count[1] += 1
            result = "right" if not wrong else ", ".join(wrong)
            print(f"{number:>2} {result:<16} {seconds[-1]:>5.1f}s  {entry['question']}", flush=True)
            if wrong and reply.figures:
                print(f"     {' '.join(reply.figures.query.split())}", flush=True)
            if wrong:
                print(
                    f"     {[(p.source, p.kind) for p in reply.parts]} {reply.filter or ''}",
                    flush=True,
                )
            lines.append(f"| {number} | {entry['question']} | {result} |")
    right = sum(count[0] for count in totals.values())
    summary = [f"{right} of {len(entries)} right"]
    summary += [f"{kind}: {good} of {asked}" for kind, (good, asked) in totals.items()]
    typical = sorted(seconds)[len(seconds) // 2]
    print("; ".join(summary), f"; typical answer {typical:.0f} seconds")
    if output:
        text = [
            "# Assistant score",
            "",
            f"**{right} of {len(entries)}** with `{ollama.CHAT_MODEL}`.",
            "",
            "Made by `finny score` from the questions and right answers in",
            "[questions.yml](questions.yml). They were written before the last round of tuning,",
            "and nothing has been tuned on them. The version before that tuning got 19 of 30 on",
            "these questions. Two earlier exams, with 18 and 21 of 30 right, are now",
            "[practice](practice.yml).",
            "",
            "| Kind of question | Right | Asked |",
            "| --- | --- | --- |",
            *(f"| {kind} | {good} | {asked} |" for kind, (good, asked) in totals.items()),
            "",
            "| # | Question | Result |",
            "| --- | --- | --- |",
            *lines,
        ]
        output.write_text("\n".join(text) + "\n", encoding="utf-8", newline="\n")
    return 0
