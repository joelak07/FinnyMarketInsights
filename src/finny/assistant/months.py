"""Find the months a question is about, and write the query that compares them.

The question model can't count back from today, so the dates never come from it. Months are counted
since year 0, which makes "three months earlier" a subtraction.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta

from finny.assistant.measures import listed

NUMBERS = "one two three four five six seven eight nine ten eleven twelve".split()
# "The last 3 months", "the previous quarter" or "last month".
RECENT = re.compile(
    rf"\b(?:last|past|latest|recent|previous|prior|preceding)\s+"
    rf"(?:(\d+|{'|'.join(NUMBERS)})\s+)?(months?|quarters?)\b"
    rf"|\b(\d+|{'|'.join(NUMBERS)})\s+(months)\s+(?:before|prior|earlier)\b",
    re.IGNORECASE,
)
SAME_MONTHS = re.compile(r"\bsame (months?|period|time|quarter)\b", re.IGNORECASE)
YEAR = re.compile(
    r"\b(this|last|the last|(the )?previous|(the )?prior) year\b|\byear before\b", re.I
)
NAMES = "jan feb mar apr may jun jul aug sep oct nov dec".split()
# "May" and "march" are also verbs, so without a year they need a word such as "in" before them.
NAMED = re.compile(
    r"\b(?:(jan(?:uary)?|feb(?:ruary)?|apr(?:il)?|june?|july?|aug(?:ust)?|sept?(?:ember)?"
    r"|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\b"
    r"|(?:(?<=in )|(?<=to )|(?<=with )|(?<=vs )|(?<=and )|(?<=of )|(?<=for ))(mar(?:ch)?|may)\b"
    r"|(mar(?:ch)?|may)(?=,? 20\d\d))(?:,? (20\d\d)\b)?",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Months:
    """The months asked for and those they are compared with, each without its last number."""

    now: tuple[int, int]
    before: tuple[int, int]
    note: str


class NotPossible(Exception):
    """The months can't be compared, with the reason to show."""


def number(day: date) -> int:
    return day.year * 12 + day.month - 1


def first_day(month: int) -> date:
    return date(month // 12, month % 12 + 1, 1)


def window(asked: re.Match, today: date) -> tuple[int, int, bool]:
    """How many months were asked for, the month after them, and if one was left out as unfinished.

    A month that isn't over can't be compared with a whole one.
    """
    said = (asked[1] or asked[3] or "1").lower()
    count = NUMBERS.index(said) + 1 if said in NUMBERS else int(said)
    over = (today + timedelta(days=1)).day == 1
    end = number(today) + over
    if (asked[2] or "").lower().startswith("quarter"):
        return count * 3, end - end % 3, False
    return count, end, not over


def named(question: str, today: date) -> list[int]:
    """The months named in the question, the latest first. Without a year, it's the latest one."""
    found = [(m[1] or m[2] or m[3], m[4]) for m in NAMED.finditer(question)]
    years = {int(year) for _, year in found if year}
    months = set()
    for name, year in found:
        month = NAMES.index(name[:3].lower())
        if year or len(years) == 1:
            months.add(int(year or min(years)) * 12 + month)
        else:
            months.add(number(today) - (number(today) - month) % 12)
    return sorted(months, reverse=True)


def span(start: int, end: int) -> str:
    """The months from start up to but not including end, such as "July to September 2026"."""
    first, last = first_day(start), first_day(end - 1)
    if first == last:
        return f"{first:%B %Y}"
    return f"{first:{'%B' if first.year == last.year else '%B %Y'}} to {last:%B %Y}"


def understand(question: str, today: date, oldest: date) -> Months | None:
    """The months to compare, or None if the question names none."""
    a_year = YEAR.search(question) or SAME_MONTHS.search(question)
    extra = ""
    if months := named(question, today):
        if len(months) > 2:
            raise NotPossible("I can only compare two months at a time.")
        start = months[0]
        other = months[1] if len(months) == 2 else start - (12 if a_year else 1)
        now, before = (start, start + 1), (other, other + 1)
        if start > number(today):
            raise NotPossible(f"The data ends on {today.day} {today:%B %Y}.")
        if start == number(today) and (today + timedelta(days=1)).day != 1:
            extra = f" {today:%B} only runs up to day {today.day}, so this isn't a fair comparison."
    elif asked := RECENT.search(question):
        count, end, unfinished = window(asked, today)
        back = 12 if a_year else count
        now, before = (end - count, end), (end - count - back, end - back)
        if unfinished:
            extra = f" {today:%B} isn't over yet, so it isn't counted."
    else:
        return None
    if now[0] >= now[1] or before[0] < number(oldest):
        raise NotPossible(f"The data only starts in {oldest:%B %Y}, so that's too far back.")
    return Months(now, before, f"{span(*now)} compared with {span(*before)}.{extra}")


def total(figure: str, months: tuple[int, int]) -> str:
    start, stop = first_day(months[0]), first_day(months[1])
    return f"sum({figure}) FILTER (WHERE period_start >= '{start}' AND period_start < '{stop}')"


def sales_query(table: str, keys: list[str], months: Months, chosen: dict[str, list[str]]) -> str:
    """Revenue and units of both periods, for each value of the keys."""
    columns = list(keys)
    for figure in ("revenue", "units"):
        now, before = total(figure, months.now), total(figure, months.before)
        columns += [
            f"{before} AS {figure}_before",
            f"{now} AS {figure}",
            f"{now} / nullif({before}, 0) - 1 AS {figure}_change",
        ]
    where = _where(table, chosen)
    query = "SELECT " + ",\n  ".join(columns) + f"\nFROM {table}{where}"
    return query + (f"\nGROUP BY {', '.join(keys)}\n" if keys else "")


def share_query(
    table: str,
    place: str,
    now: str,
    before: str,
    chosen: dict[str, list[str]],
    more: Sequence[str] = (),
    units: tuple[str, str] = ("NULL", "NULL"),
    share_last: bool = False,
) -> str:
    """Each brand's part of all sales in both periods, with its revenue or units if `more` says so.
    The brands are only chosen at the end, because the others are needed for the total."""
    keys = f"{place}, brand" if place else "brand"
    over = f"OVER (PARTITION BY {place})" if place else "OVER ()"
    where = _where(table, {k: v for k, v in chosen.items() if k != "brand"})
    brands = f"\nWHERE {listed('brand', chosen['brand'])}" if chosen.get("brand") else ""
    extra = "".join(
        f",\n  {figure}_before, {figure},"
        f" {figure} / nullif({figure}_before, 0) - 1 AS {figure}_change"
        for figure in more
    )
    share = ",\n  market_share, 100 * (market_share - share_before) AS share_change_points"
    # The name of a single brand would be the same on every row.
    shown = place if place and len(chosen.get("brand", [])) == 1 else keys
    figures = f"{extra}{share}" if share_last else f",\n  share_before{share}{extra}"
    return (
        f"SELECT {shown}{figures}\n"
        "FROM (\n  SELECT *, revenue_before / nullif(sum(revenue_before) "
        f"{over}, 0) AS share_before,\n"
        f"    revenue / nullif(sum(revenue) {over}, 0) AS market_share\n"
        f"  FROM (\n    SELECT {keys}, {now} AS revenue,\n      {before} AS revenue_before,\n"
        f"      {units[0]} AS units, {units[1]} AS units_before\n"
        f"    FROM {table}{where}\n    GROUP BY {keys}\n  ) AS sales\n) AS shares{brands}\n"
    )


def _where(table: str, chosen: dict[str, list[str]]) -> str:
    where = ["period_type = 'month'"] if table == "mart_brand_share" else []
    where += [listed(column, values) for column, values in chosen.items() if values]
    return f"\nWHERE {' AND '.join(where)}" if where else ""
