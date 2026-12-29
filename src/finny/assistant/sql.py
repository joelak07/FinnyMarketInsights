"""Let the model write a query, and run it where it can't do any harm.

Three limits protect the database, and none of them trusts the model:

- The `assistant` account can only read the answer tables, and only for a few seconds.
- The query runs as a cursor, which Postgres refuses for anything but one SELECT.
- Only the first rows are fetched.
"""

from __future__ import annotations

import os
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date

import psycopg

from finny.assistant import ollama

POSTGRES = os.environ.get(
    "FINNY_ASSISTANT_POSTGRES", "postgresql://assistant:assistant@127.0.0.1:5433/finny"
)
MAX_ROWS = 200
ATTEMPTS = 3
RECENT_MONTHS = re.compile(r"\b(last|past|previous) (\w+ )?(months?|quarters?)\b", re.IGNORECASE)
# "Which brands", "what brands" or "list the brands" asks for more than one.
SEVERAL = re.compile(
    r"which\b[\w\s]*?\b(?:brands|products|companies|categories)\b"
    r"|(?:which|what|list|name|show)(?: \w+){0,2}? "
    r"(?:brands|products|companies|categories|countries|regions)\b",
    re.IGNORECASE,
)

RULES = """You write one PostgreSQL SELECT query that answers a question about a market.
Use only this table and these columns:

{table}

Rules:
- Reply with the query only.
- Select the name that was asked for and the figure that proves it, and nothing else.
- Filter on a brand, category or product only if the question names one.
- Asked for one ("which brand"), use LIMIT 1. Asked for several ("which brands"), use no LIMIT.
- What fell, dropped or lost the most has the lowest change, so sort it upwards, without DESC.
- Asked for a total or a number of things, use sum() or count().
- The figures are up to {today}. "This year" needs no filter on a date.
- If there is a period_type, it is 'year to date' unless the question names a month."""


@dataclass
class Answer:
    query: str = ""
    columns: list[str] = field(default_factory=list)
    rows: list[tuple] = field(default_factory=list)
    error: str | None = None


def connect() -> psycopg.Connection:
    return psycopg.connect(POSTGRES, connect_timeout=5)


def tables(db: psycopg.Connection) -> dict[str, str]:
    """Each table with its columns. The words come from dbt/models/models.yml."""
    found: dict[str, str] = {}
    rows = db.execute("""
        SELECT c.relname, obj_description(c.oid), a.attname, format_type(a.atttypid, NULL),
               col_description(c.oid, a.attnum)
        FROM pg_class c JOIN pg_attribute a ON a.attrelid = c.oid
        WHERE c.relnamespace = 'marts'::regnamespace AND c.relkind = 'r'
          AND a.attnum > 0 AND NOT a.attisdropped
        ORDER BY c.relname, a.attnum
    """)
    for table, about, column, kind, meaning in rows:
        found.setdefault(table, f"{table}: {about}\n")
        # A column without a description is not worth the model's limited attention.
        if meaning:
            found[table] += f"  {column} {kind}: {meaning}\n"
    return found


def clean(reply: str) -> str:
    """Take the query out of the reply. Models like to wrap it in Markdown."""
    block = re.search(r"```(?:sql)?\s*(.+?)```", reply, re.DOTALL | re.IGNORECASE)
    query = (block.group(1) if block else reply).strip()
    # Postgres puts empty values first when sorting from high to low, which is never wanted here.
    query = re.sub(r"\bDESC\b(?!\s+NULLS)", "DESC NULLS LAST", query, flags=re.IGNORECASE)
    return query.rstrip("; \n")


def run(query: str) -> Answer:
    answer = Answer(query)
    try:
        # A named cursor is sent as DECLARE ... CURSOR FOR, which only accepts one SELECT.
        with connect() as db, db.cursor(name="answer") as cursor:
            cursor.execute(query)
            answer.rows = cursor.fetchmany(MAX_ROWS)
            answer.columns = [column.name for column in cursor.description]
    except psycopg.Error as error:
        said = (error.diag.message_primary, error.diag.message_hint)
        answer.error = ". ".join(filter(None, said)) or str(error).strip() or type(error).__name__
    return answer


def check(question: str, query: str, not_named: list[str], named: Sequence[str] = ()) -> str | None:
    """Mistakes that Postgres can't notice, because the query is valid but answers wrongly."""
    copied = [brand for brand in not_named if f"'{brand}'" in query]
    if copied:
        return f"The question doesn't mention {copied[0]}"
    # Without this, the share of one brand's shampoo could be answered with the whole brand's.
    ignored = [name for name in named if f"'{name}'" not in query]
    if ignored:
        return f"The question is about {ignored[0]}, so filter on '{ignored[0]}'"
    # The date of a launch says nothing about when something was sold.
    dates = r"_start\b|_date\b" if "launch" in question.lower() else r"_start\b|\bchange_date\b"
    if RECENT_MONTHS.search(question) and not re.search(dates, query):
        return "The question is about recent months, so filter on their dates"
    if re.search(r"\b(now\(|current_date|current_timestamp)", query, re.IGNORECASE):
        return "Today is not the real date, so write the dates in the query"
    several = SEVERAL.match(question)
    if several and re.search(r"\bLIMIT 1$", query, re.IGNORECASE):
        return f"The question asks for all {several[0].split()[-1]}, so remove the LIMIT"
    return None


def ask(
    question: str,
    about: str,
    today: object,
    examples: list[tuple],
    not_named: list[str],
    named: Sequence[str] = (),
) -> Answer:
    """Write a query and run it. If it is refused, the model gets the reason and tries again.

    `not_named` are the names the question doesn't mention. The model sometimes copies one from
    an example, which would give a wrong answer that looks right. `named` are those it does mention,
    and the query must use them all.
    """
    messages = [{"role": "system", "content": RULES.format(table=about, today=today)}]
    for example, query in examples:
        messages += [
            {"role": "user", "content": example},
            {"role": "assistant", "content": query},
        ]
    messages.append({"role": "user", "content": question})
    answer = Answer(error="No query was written")
    for _ in range(ATTEMPTS):
        query = clean(ollama.chat(messages))
        mistake = check(question, query, not_named, named)
        answer = Answer(query, error=mistake) if mistake else run(query)
        if len(answer.rows) > 1 and not any(isinstance(v, str | date) for v in answer.rows[0]):
            # A list of figures means nothing without the names they belong to.
            answer = Answer(query, error="Also select the name that each figure belongs to")
        if not answer.error:
            break
        messages += [
            {"role": "assistant", "content": answer.query},
            {"role": "user", "content": f"That is wrong: {answer.error}. Write a corrected query."},
        ]
    return answer
