"""The analyst's dashboard: one page for each question.

Run it with: docker compose up -d dashboard, then open http://127.0.0.1:8501
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal

import altair as alt
import charts
import pandas as pd
import psycopg
import reports
import streamlit as st

from finny.assistant import answer, months

# The company the analyst works for. All other companies are its competitors.
COMPANY = "Castellan Brands"
EVERY_CATEGORY = "All categories"
EVERY_REGION = "All regions"
EVERY_PRODUCT = "All products"
MEASURES = {"Revenue": ("revenue", "$,.3s"), "Units": ("units", ",.3s")}


def day(value: date) -> str:
    return f"{value.day} {value:%B %Y}"


def last_months(today: date, count: int) -> date:
    """The first day of the last `count` calendar months, counting the one today is in."""
    return months.first_day(months.number(today) - count + 1)


def signed(value: float, unit: str = "%") -> str:
    return f"{value:+.1f}{unit}"


def mark_owner(frame: pd.DataFrame) -> pd.DataFrame:
    group = frame["brand"].isin(my_brands()).map({True: charts.MINE, False: charts.OTHERS})
    return frame.assign(group=group)


def my_brands() -> list[str]:
    brands = reports.brands()
    return brands[brands["owner"] == COMPANY]["brand"].tolist()


def brand_choice(column, key: str) -> str:
    """Your own brands come first in the list."""
    mine = my_brands()
    others = [b for b in reports.brands()["brand"] if b not in mine]
    return column.selectbox("Brand", mine + others, key=key)


def products_page() -> None:
    st.header("Which products sold better this year than last?")
    left, middle, right = st.columns(3)
    category = left.selectbox("Category", [EVERY_CATEGORY, *reports.categories()])
    measure = middle.selectbox("Measure", list(MEASURES))
    only_mine = right.selectbox("Products from", ["Every brand", "Your brands"])
    column, number = MEASURES[measure]

    rows = mark_owner(reports.products())
    if category != EVERY_CATEGORY:
        rows = rows[rows["category"] == category]
    if only_mine != "Every brand":
        rows = rows[rows["group"] == charts.MINE]
    rows = rows.assign(change=rows[column] - rows[f"{column}_last_year"])
    compared, new = rows[~rows["is_new"]], rows[rows["is_new"]]

    now, before = compared[column].sum(), compared[f"{column}_last_year"].sum()
    one, two, three = st.columns(3)
    shown = f"${now / 1e6:,.1f}M" if measure == "Revenue" else f"{now / 1e6:,.2f}M"
    one.metric(f"{measure} this year", shown, signed(100 * (now / before - 1)) + " on last year")
    two.metric("Products that grew", f"{(compared['change'] > 0).sum()} of {len(compared)}")
    three.metric("New products, not compared", len(new))

    tooltip = [
        alt.Tooltip("product_name:N", title="Product"),
        alt.Tooltip(f"{column}:Q", title="This year", format=number),
        alt.Tooltip(f"{column}_last_year:Q", title="Last year", format=number),
        alt.Tooltip(f"{column}_growth:Q", title="Growth", format="+.1%"),
    ]
    ranked = compared.sort_values("change", ascending=False)
    # Without this, a short list would show the same product as a riser and a faller.
    risers, fallers = ranked[ranked["change"] > 0].head(10), ranked[ranked["change"] < 0].tail(10)
    for title, part in (("Biggest rises", risers), ("Biggest falls", fallers)):
        st.subheader(title)
        if part.empty:
            st.write("None for this choice.")
            continue
        charts.show(
            charts.bars(
                part,
                "product_name",
                "change",
                f"Change in {measure.lower()} on last year",
                number,
                tooltip=tooltip,
                largest_first=title == "Biggest rises",
            )
        )
    if not new.empty:
        st.subheader("New products")
        st.caption("Launched this year or last, so there is no fair comparison.")
        table(
            new.sort_values(column, ascending=False),
            ["product_name", "brand", "category", "launch_date", "revenue", "units"],
        )
    with st.expander("Every product as a table"):
        table(
            ranked,
            [
                "product_name",
                "brand",
                "category",
                "revenue",
                "revenue_last_year",
                "revenue_growth",
                "units",
                "units_last_year",
                "units_growth",
            ],
        )


def share_page() -> None:
    st.header("Which brands are losing market share?")
    left, middle, right = st.columns(3)
    category = left.selectbox("Category", reports.categories())
    measure = middle.selectbox("Share of", list(MEASURES))
    brand = brand_choice(right, "share_brand")
    prefix = "revenue" if measure == "Revenue" else "unit"
    share, before = f"{prefix}_share", f"{prefix}_share_last_year"
    points = "share_change_points" if measure == "Revenue" else "unit_share_change_points"

    year = mark_owner(reports.share(category, "year to date"))
    year = year.assign(**{before: year[before].fillna(0)})
    # A brand that is new to the category went from nothing to its share.
    year[points] = year[points].fillna(100 * (year[share] - year[before]))
    chosen = year[year["brand"] == brand]
    if chosen.empty:
        st.info(f"{brand} sells nothing in {category.lower()}.")
    else:
        row = chosen.iloc[0]
        st.metric(
            f"{brand}, share of {category.lower()} this year",
            f"{row[share]:.1%}",
            signed(row[points], " points") + " on last year",
        )
    st.subheader("Change in share, this year against last")
    charts.show(
        charts.bars(
            year,
            "brand",
            points,
            "Percentage points",
            "+.1f",
            tooltip=[
                alt.Tooltip("brand:N", title="Brand"),
                alt.Tooltip(f"{share}:Q", title="This year", format=".1%"),
                alt.Tooltip(f"{before}:Q", title="Last year", format=".1%"),
                alt.Tooltip(f"{points}:Q", title="Change in points", format="+.2f"),
            ],
        )
    )
    st.subheader("Share by month")
    monthly = reports.share(category, "month")
    if not chosen.empty:
        st.caption(f"{brand} in blue, every other brand in grey. Choose another brand above.")
    charts.show(
        charts.highlighted_lines(
            monthly, "period_start", share, "brand", brand, f"Share of {measure.lower()}", ".0%"
        )
    )
    with st.expander("As a table"):
        table(year.sort_values(points), ["brand", share, before, points])


def places_page() -> None:
    st.header("Which countries and regions are doing better?")
    left, middle = st.columns(2)
    kind = left.selectbox("Compare", ["Regions", "Countries"])
    column = {"Regions": "region", "Countries": "country"}[kind]
    rows = reports.places(column)
    if kind == "Countries":
        region = middle.selectbox("Region", [EVERY_REGION, *sorted(rows["region"].unique())])
        if region != EVERY_REGION:
            rows = rows[rows["region"] == region]
    tooltip = [
        alt.Tooltip(f"{column}:N", title=column.capitalize()),
        alt.Tooltip("revenue:Q", title="Revenue", format="$,.3s"),
        alt.Tooltip("revenue_last_year:Q", title="Last year", format="$,.3s"),
        alt.Tooltip("revenue_growth:Q", title="Growth", format="+.1%"),
        alt.Tooltip("top_brand:N", title="Biggest brand"),
    ]
    parts = (
        ("Growth in revenue on last year", "revenue_growth", "+.1%"),
        ("Revenue this year", "revenue", "$,.3s"),
    )
    for box, (title, value, number) in zip(st.columns(2), parts, strict=True):
        with box:
            st.subheader(title)
            chart = charts.bars(
                rows.assign(group=title),
                column,
                value,
                title,
                number,
                domain=(title, ""),
                legend=False,
                tooltip=tooltip,
            )
            charts.show(chart)

    st.subheader("Brands in one place")
    left, right = st.columns(2)
    place = left.selectbox(column.capitalize(), rows[column].tolist(), key=f"place_{column}")
    category = right.selectbox(
        "Category", [EVERY_CATEGORY, *reports.categories()], key="place_category"
    )
    chosen = None if category == EVERY_CATEGORY else category
    brands = mark_owner(reports.place_brands(column, place, chosen))
    charts.show(
        charts.bars(
            brands,
            "brand",
            "revenue_share",
            f"Market share in {place} this year",
            ".1%",
            tooltip=[
                alt.Tooltip("brand:N", title="Brand"),
                alt.Tooltip("revenue_share:Q", title="This year", format=".1%"),
                alt.Tooltip("revenue_share_last_year:Q", title="Last year", format=".1%"),
                alt.Tooltip("share_change_points:Q", title="Change in points", format="+.2f"),
            ],
        )
    )
    with st.expander("As a table"):
        names = ["country", "region"] if kind == "Countries" else ["region"]
        figures = ["revenue", "revenue_growth", "revenue_share", "units", "units_growth"]
        table(rows, [*names, *figures, "top_brand", "rating", "return_rate"])
        shares = ["revenue_share", "revenue_share_last_year", "share_change_points"]
        table(brands, ["brand", "revenue", *shares])


def scorecard_page() -> None:
    st.header("Which brands are doing better overall?")
    st.caption(
        "This year against the same dates last year. Each measure stands alone, because one "
        "combined score would hide the trade-offs."
    )
    rows = mark_owner(reports.scorecard())
    rows = rows.assign(
        yours=rows["group"].eq(charts.MINE),
        rating_change=rows["rating"] - rows["rating_last_year"],
    ).sort_values(["yours", "revenue"], ascending=False)
    table(
        rows,
        [
            "yours",
            "brand",
            "owner",
            "revenue",
            "revenue_growth",
            "market_share",
            "share_change_points",
            "price_index",
            "rating",
            "rating_change",
            "return_rate",
        ],
    )
    st.caption(
        "Price level compares a brand with the average price in the categories it sells in: "
        "1.10 is 10% dearer."
    )
    st.subheader("Growth in revenue on last year")
    charts.show(charts.bars(rows, "brand", "revenue_growth", "Growth", "+.1%"))


def price_page() -> None:
    st.header("Did a price change help or hurt?")
    events = reports.price_events()
    if events.empty:
        st.info("No price change has 28 days of sales on both sides yet.")
        return
    left, right = st.columns(2)
    brand = brand_choice(left, "price_brand")
    mine = events[events["brand"] == brand].reset_index(drop=True)
    if mine.empty:
        st.info(f"{brand} has not changed its regular prices.")
        return
    names = [
        f"{day(e.change_date)}: {signed(100 * e.price_change)} on {e.products} products"
        for e in mine.itertuples()
    ]
    event = mine.iloc[names.index(right.selectbox("Price change", names))]
    rows = reports.price_impact(brand, event["change_date"])
    # Products of one brand share the same rivals at a retailer, so count those rivals once.
    rivals = rows.drop_duplicates(["category", "retailer_id"])

    def change(frame: pd.DataFrame, column: str) -> float:
        return frame[f"{column}_after"].sum() / frame[f"{column}_before"].sum() - 1

    units, revenue = change(rows, "units"), change(rows, "revenue")
    other_units, other_revenue = change(rivals, "others_units"), change(rivals, "others_revenue")
    gap = 100 * (revenue - other_revenue)
    verdict = "hurt" if gap < -2 else "helped" if gap > 2 else "made little difference to"
    st.subheader(f"It {verdict} {brand}'s revenue")
    st.write(
        f"In the 28 days after the change, revenue moved {signed(100 * revenue)} while other "
        f"brands in the same categories and shops moved {signed(100 * other_revenue)}."
    )
    for title, own, others in (
        ("Units sold", units, other_units),
        ("Revenue", revenue, other_revenue),
    ):
        st.markdown(f"**{title}, 28 days after against 28 days before**")
        frame = pd.DataFrame(
            {
                "who": [brand, "Other brands"],
                "change": [own, others],
                "group": [brand, "Other brands"],
            }
        )
        charts.show(
            charts.bars(
                frame,
                "who",
                "change",
                "Change",
                "+.1%",
                domain=(brand, "Other brands"),
                legend=False,  # Each bar is already named.
                at_least=0.05,
            )
        )
    with st.expander("Each product and retailer as a table"):
        table(
            rows.sort_values("units_change"),
            [
                "product_name",
                "retailer_id",
                "old_price",
                "new_price",
                "units_before",
                "units_after",
                "units_change",
                "others_units_change",
                "revenue_change",
            ],
        )


def reviews_page() -> None:
    st.header("What do customers praise or complain about?")
    left, middle, right = st.columns(3)
    brand = brand_choice(left, "review_brand")
    listed = reports.products().query("brand == @brand").sort_values("product_name")
    names = dict(zip(listed["product_name"], listed["product_id"], strict=True))
    product = names.get(middle.selectbox("Product", [EVERY_PRODUCT, *names]))
    today = reports.report_date()
    periods = {
        "This year": date(today.year, 1, 1),
        "Last 3 months": last_months(today, 3),
        "All time": date(2000, 1, 1),
    }
    start = periods[right.selectbox("Period", list(periods))]

    monthly = reports.themes(brand, product)
    recent = monthly[monthly["month_start"] >= start]
    if recent.empty:
        st.info("There are no reviews for this choice.")
        return
    totals = recent.groupby("theme", as_index=False)[["reviews", "positive", "negative"]].sum()
    columns = st.columns(2)
    parts = (
        ("Praise", "positive", "4 or 5 stars", "mine"),
        ("Complaints", "negative", "1 or 2 stars", "bad"),
    )
    for column, (title, kind, stars, colour) in zip(columns, parts, strict=True):
        with column:
            st.subheader(title)
            frame = totals.assign(rate=totals[kind] / totals["reviews"], group=title)
            chart = charts.bars(
                frame,
                "theme",
                "rate",
                f"Reviews of the theme with {stars}",
                ".0%",
                domain=(title, ""),
                legend=False,
                colours=(colour, colour),
                tooltip=[
                    alt.Tooltip("theme:N", title="Theme"),
                    alt.Tooltip(f"{kind}:Q", title=f"Reviews with {stars}"),
                    alt.Tooltip("reviews:Q", title="All reviews of the theme"),
                    alt.Tooltip("rate:Q", title="Share", format=".1%"),
                ],
            )
            charts.show(chart)

    ordered = totals.sort_values("negative", ascending=False)["theme"].tolist()
    theme = st.selectbox("Look closer at a theme", ordered)
    one = monthly[monthly["theme"] == theme]
    # A share, not a count, so that the unfinished month doesn't look like an improvement.
    one = one.assign(rate=one["negative"] / one["reviews"])
    st.subheader(f"Complaints about {theme}, by month")
    charts.show(
        charts.line(one, "month_start", "rate", f"Reviews about {theme} with 1 or 2 stars", ".0%")
    )
    st.subheader("Latest complaints")
    found = reports.reviews(brand, product, theme, start)
    if found.empty:
        st.write("None in this period.")
    for review in found.itertuples():
        stars = "★" * review.rating + "☆" * (5 - review.rating)
        st.markdown(f"{stars} {review.review_text}")
        st.caption(f"{review.product_name}, {day(review.event_date)}")
    with st.expander("Themes as a table"):
        table(
            totals.sort_values("negative", ascending=False),
            ["theme", "reviews", "positive", "negative"],
        )


ASK = "Ask Finny!"
FINNY = ":material/forum:"
SUGGESTIONS = [
    "Which countries are growing the fastest?",
    "What do people dislike about Corvane shampoo?",
    "How much market share did Avelisse lose, and what do its customers complain about?",
    "What is Oakhollow's rating, and what do its fans say?",
]
CHAT_STYLE = """<style>
[data-testid="stMainBlockContainer"], [data-testid="stBottomBlockContainer"] {
    max-width: 60rem; padding-left: 1rem; padding-right: 1rem;
}
[data-testid="stBottomBlockContainer"] { padding-bottom: 1.5rem; }
[data-testid="stChatInput"], [data-testid="stChatInput"] > div { border-radius: 1.8rem; }
[data-testid="stChatInput"] > div, [data-testid="stChatInput"] > div:focus-within {
    border-color: color-mix(in srgb, currentColor 25%, transparent) !important;
}
[class*="st-key-asked"] {
    width: fit-content; max-width: 80%; margin: 1rem 0 0.5rem auto; padding: 0.6rem 1.1rem;
    border-radius: 1.4rem; background: color-mix(in srgb, currentColor 9%, transparent);
}
[class*="st-key-asked"] p, [class*="st-key-asked"] [data-testid="stMarkdownContainer"] {
    margin: 0;
}
[class*="st-key-answered"] [data-testid="stExpander"] details { border: none; }
[class*="st-key-answered"] [data-testid="stExpander"] summary {
    width: fit-content; padding-left: 0; background: none; opacity: 0.75;
}
.st-key-welcome { padding-top: 14vh; }
.st-key-welcome h1, .st-key-welcome [data-testid="stMarkdownContainer"] > p {
    text-align: center; width: 100%;
}
.st-key-welcome button { border-radius: 1.4rem; }
</style>"""


def ask_page() -> None:
    st.html(CHAT_STYLE)
    chat = st.session_state.setdefault("chat", [])
    if chat:
        st.sidebar.button("New chat", icon=":material/edit_square:", on_click=chat.clear)
    typed = st.chat_input(
        "Ask Finny about brands, countries, products, prices or reviews", max_chars=300
    )
    question = (typed or st.session_state.pop("suggested", "") or "").strip()
    # The welcome has its own place on the page. Otherwise the first question would take its place,
    # and Streamlit would show the old buttons inside the bubble until the answer is ready.
    place = st.empty()
    if not chat and not question:
        with place:
            welcome()
        return
    for number, turn in enumerate(chat):
        show_turn(number, turn)
    if question:
        bubble(len(chat), question)
        with st.spinner("Finny is thinking"):
            chat.append(respond(question, chat))
        # Draw everything again, so that the new answer gets its place in the conversation.
        st.rerun()
    if any(turn.get("reply") and not turn["reply"].message for turn in chat):
        st.caption("Finny makes mistakes. Open the query or the reviews to check an answer.")


def welcome() -> None:
    def suggest(text: str) -> None:
        st.session_state.suggested = text

    with st.container(key="welcome", horizontal_alignment="center"):
        st.title(ASK, anchor=False)
        st.markdown("Hi, I'm Finny. What would you like to know about the market?")
        for text in SUGGESTIONS:
            st.button(text, on_click=suggest, args=(text,))


def respond(question: str, chat: list[dict]) -> dict:
    turn = {"question": question}
    try:
        names, _, _ = answer.load()
        earlier = next((t for t in reversed(chat) if t.get("reply") and t["reply"].parts), {})
        if more := answer.others(question, earlier.get("reply")):
            turn["continues"] = bool(more.parts)
            turn["meant"] = earlier["meant"] if more.parts else question
            turn["reply"] = more
        elif whole := answer.against_others(question, earlier.get("reply"), names):
            turn["meant"], turn["reply"] = whole.question, whole
            turn["compared"] = bool(whole.parts)
        elif picked := (
            answer.from_list(question, earlier.get("reply"), names)
            or answer.whole_list(question, earlier.get("reply"), names)
        ):
            turn["meant"], turn["reply"] = picked.question, picked
        else:
            turn["meant"] = (
                answer.compared(question, earlier.get("reply"), names)
                or answer.with_breakdown(question, earlier.get("reply"), names)
                or answer.with_measure(question, earlier.get("reply"), names)
                or answer.follow_up(question, earlier.get("meant"), names)
            )
            if turn["meant"] == answer.with_full_places(question):
                turn["meant"] = answer.with_subject(question, earlier.get("reply"), names)
            ours = my_brands()
            turn["reply"] = answer.our_list(turn["meant"], ours, names)
            if not turn["reply"]:
                turn["meant"] = answer.with_our_brands(turn["meant"], ours, names)
                turn["reply"] = answer.answer(turn["meant"])
    except OSError:
        turn["error"] = (
            "The assistant is not running. Start it with: "
            "`docker compose up -d dashboard review-index`"
        )
    except psycopg.errors.UndefinedTable:
        turn["error"] = (
            "The reports or the review index are missing. Run the market_reports pipeline, then "
            "`docker compose up review-index`"
        )
    return turn


def bubble(number: int, question: str) -> None:
    with st.container(key=f"asked{number}"):
        st.markdown(plain(question))


def show_turn(number: int, turn: dict) -> None:
    bubble(number, turn["question"])
    with st.container(key=f"answered{number}"):
        if "error" in turn:
            st.error(turn["error"])
            return
        if turn["meant"] != turn["question"]:
            start = "The others for" if turn.get("continues") else "Understood as"
            start = "Next to the others, for" if turn.get("compared") else start
            st.caption(f"{start}: {plain(turn['meant'])}")
        reply = turn["reply"]
        if reply.message:
            st.markdown(plain(reply.message))
        if reply.note:
            st.caption(plain(reply.note))
        if reply.figures:
            show_figures(reply.figures)
        if reply.found:
            show_reviews(reply)


def show_figures(figures) -> None:
    if figures.error:
        st.write("I couldn't write a working query for that. Try other words, or use the pages.")
    elif not figures.rows:
        st.write("I found nothing for that.")
    else:
        frame = pd.DataFrame(figures.rows, columns=figures.columns)
        for name in frame.columns:
            if frame[name].map(lambda value: isinstance(value, Decimal)).any():
                frame[name] = frame[name].astype(float)
        # Big figures cut off a long name, such as a product's.
        fits = all(len(str(value)) <= 16 for value in frame.iloc[0] if isinstance(value, str))
        if len(frame) == 1 and len(frame.columns) <= 4 and fits:
            for column, name in zip(st.columns(len(frame.columns)), frame.columns, strict=True):
                column.metric(heading(name)[0], shown(name, frame[name].iloc[0]))
        else:
            table(frame, list(frame.columns))
    with st.expander("How I got this", icon=":material/database:"):
        st.code(figures.query, language="sql", wrap_lines=True)


def show_reviews(reply) -> None:
    found, wanted = reply.found, reply.filter
    stars = {"low": " with 1 or 2 stars", "high": " with 4 or 5 stars", "any": ""}[wanted.stars]
    about = " ".join(filter(None, [wanted.brand, wanted.category])) or "all products"
    if place := wanted.country or wanted.region:
        about += f" in {place}"
    if not found.reviews:
        st.write(f"There are no reviews of {about}{stars} this year.")
        return
    if reply.summary:
        st.markdown(plain(reply.summary))
    else:
        st.write("I couldn't sum these up reliably, but here are the closest reviews.")
    themes = ", ".join(f"{theme} ({count:,})" for theme, count in found.themes[:3])
    st.markdown(
        f"Mentioned most in the {found.total:,} reviews of {about}{stars} "
        f"since {day(found.since)}: {themes}."
    )
    title = f"The {len(found.reviews)} closest reviews"
    with st.expander(title, icon=":material/reviews:", expanded=not reply.summary):
        for number, review in enumerate(found.reviews, 1):
            rating = "★" * review["rating"] + "☆" * (5 - review["rating"])
            st.markdown(f"\\[{number}\\] {rating} {plain(review['review_text'])}")
            more = review["same"] - 1
            others = f", and {more:,} more in the same words" if more else ""
            st.caption(
                f"{review['product_name']}, {day(review['event_date'])}, {review['country']}, "
                f"review {review['review_id'][:8]}{others}"
            )


def heading(name: str) -> tuple[str, str | None]:
    """A column's title and number format. The model may invent a name of its own."""
    return _COLUMNS.get(name, (name.replace("_", " ").capitalize(), None))


def shown(name: str, value) -> str:
    """One value as text, in the same format as in a table."""
    number = heading(name)[1]
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return "None"
    if isinstance(value, date):
        return day(value)
    if isinstance(value, str) or isinstance(value, bool):
        return str(value)
    if number == "percent":
        return f"{value:.1%}"
    if number == "dollar":
        return f"{'-' if value < 0 else ''}${abs(value):,.2f}"
    if number and number.startswith("%"):
        return number % value
    return f"{value:,.2f}".rstrip("0").rstrip(".") if isinstance(value, float) else f"{value:,}"


def plain(text: str) -> str:
    """Show the text as it is, not as formatting, links or formulas."""
    return re.sub(r"([\\`*_{}\[\]()#+!$|<>~:])", r"\\\1", text)


_COLUMNS = {
    "product_name": ("Product", None),
    "product_id": ("Product ID", None),
    "brand": ("Brand", None),
    "owner": ("Company", None),
    "yours": ("Yours", None),
    "category": ("Category", None),
    "country": ("Country", None),
    "region": ("Region", None),
    "countries": ("Countries", "localized"),
    "top_brand": ("Biggest brand", None),
    "retailer_id": ("Retailer", None),
    "theme": ("Theme", None),
    "launch_date": ("Launched", None),
    "revenue": ("Revenue", "dollar"),
    "revenue_last_year": ("Revenue last year", "dollar"),
    "revenue_growth": ("Revenue growth", "percent"),
    "units": ("Units", "localized"),
    "units_last_year": ("Units last year", "localized"),
    "units_growth": ("Unit growth", "percent"),
    "market_share": ("Market share", "percent"),
    "share_before": ("Share before", "percent"),
    "revenue_share": ("Share this year", "percent"),
    "revenue_share_last_year": ("Share last year", "percent"),
    "unit_share": ("Share this year", "percent"),
    "unit_share_last_year": ("Share last year", "percent"),
    "share_change_points": ("Change in points", "%+.2f"),
    "unit_share_change_points": ("Change in points", "%+.2f"),
    "price_index": ("Price level", "%.2f"),
    "rating": ("Rating", "%.2f"),
    "rating_change": ("Rating change", "%+.2f"),
    "return_rate": ("Return rate", "percent"),
    "old_price": ("Old price", "dollar"),
    "new_price": ("New price", "dollar"),
    "revenue_before": ("Revenue before", "dollar"),
    "units_before": ("Units before", "localized"),
    "units_after": ("Units after", "localized"),
    "units_difference": ("Difference in units", "localized"),
    "revenue_difference": ("Difference in revenue", "dollar"),
    "return_rate_change": ("Return rate change", "percent"),
    "price_change": ("Price change", "percent"),
    "change_date": ("Changed on", None),
    "units_change": ("Change in units", "percent"),
    "others_units_change": ("Other brands", "percent"),
    "revenue_change": ("Change in revenue", "percent"),
    "reviews": ("Reviews", "localized"),
    "positive": ("4 or 5 stars", "localized"),
    "negative": ("1 or 2 stars", "localized"),
}


def table(frame: pd.DataFrame, columns: list[str]) -> None:
    config = {}
    # Show short tables whole. Longer ones scroll.
    height = 35 * (min(len(frame), 20) + 1) + 3
    for name in columns:
        label, number = heading(name)
        if number:
            config[name] = st.column_config.NumberColumn(label, format=number)
        else:
            config[name] = label
    st.dataframe(
        frame[columns], column_config=config, hide_index=True, width="stretch", height=height
    )


PAGES = {
    "Products": (products_page, "products"),
    "Market share": (share_page, "share"),
    "Countries and regions": (places_page, "places"),
    "Brand scorecard": (scorecard_page, "scorecard"),
    "Price changes": (price_page, "prices"),
    "Reviews": (reviews_page, "reviews"),
    ASK: (ask_page, "ask"),
}


def main() -> None:
    st.set_page_config("Finny Market Insights", layout="wide")
    page = st.navigation(
        [
            st.Page(run, title=title, url_path=path, icon=FINNY if title == ASK else None)
            for title, (run, path) in PAGES.items()
        ]
    )
    try:
        st.sidebar.markdown(f"**{COMPANY}**")
        st.sidebar.caption(f"Your brands: {', '.join(my_brands())}")
        st.sidebar.caption(
            f"Complete up to {day(reports.report_date())}, the last finished day of the simulated "
            "market. The brands and figures are not real."
        )
        page.run()
    except psycopg.errors.UndefinedTable:
        st.error("The reports have not been built yet. Run the market_reports pipeline first.")
    except psycopg.OperationalError:
        st.error("The database can't be reached. Start it with: docker compose up -d postgres")


if __name__ == "__main__":
    main()
