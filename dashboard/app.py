"""The analyst's dashboard: one page for each question.

Run it with: docker compose up -d dashboard, then open http://127.0.0.1:8501
"""

from __future__ import annotations

from datetime import date, timedelta

import altair as alt
import charts
import pandas as pd
import psycopg
import reports
import streamlit as st

EVERY_CATEGORY = "All categories"
EVERY_PRODUCT = "All products"
MEASURES = {"Revenue": ("revenue", "$,.3s"), "Units": ("units", ",.3s")}


def day(value: date) -> str:
    return f"{value.day} {value:%B %Y}"


def signed(value: float, unit: str = "%") -> str:
    return f"{value:+.1f}{unit}"


def mark_owner(frame: pd.DataFrame) -> pd.DataFrame:
    group = frame["brand"].isin(my_brands()).map({True: charts.MINE, False: charts.OTHERS})
    return frame.assign(group=group)


def my_brands() -> list[str]:
    brands = reports.brands()
    return brands[brands["owner"] == st.session_state.owner]["brand"].tolist()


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
    only_mine = right.selectbox("Products from", ["Every company", st.session_state.owner])
    column, number = MEASURES[measure]

    rows = mark_owner(reports.products())
    if category != EVERY_CATEGORY:
        rows = rows[rows["category"] == category]
    if only_mine != "Every company":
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
        "Last 3 months": (today.replace(day=1) - timedelta(days=62)).replace(day=1),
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


_COLUMNS = {
    "product_name": ("Product", None),
    "product_id": ("Product ID", None),
    "brand": ("Brand", None),
    "owner": ("Company", None),
    "yours": ("Yours", None),
    "category": ("Category", None),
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
    "units_before": ("Units before", "localized"),
    "units_after": ("Units after", "localized"),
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
    height = 35 * (min(len(frame), 15) + 1) + 3
    for name in columns:
        label, number = _COLUMNS[name]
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
    "Brand scorecard": (scorecard_page, "scorecard"),
    "Price changes": (price_page, "prices"),
    "Reviews": (reviews_page, "reviews"),
}


def main() -> None:
    st.set_page_config("Finny Market Insights", layout="wide")
    page = st.navigation(
        [st.Page(run, title=title, url_path=path) for title, (run, path) in PAGES.items()]
    )
    try:
        owners = sorted(reports.brands()["owner"].unique())
        st.sidebar.selectbox("Your company", owners, key="owner")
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
