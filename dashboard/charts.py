"""The charts. Your brands are blue and competitors are grey on every page.

Twelve brands can't have twelve colours that everyone can tell apart, so colour only answers
the question that matters here: is this brand yours?
"""

from __future__ import annotations

import altair as alt
import pandas as pd
import streamlit as st

MINE, OTHERS = "Your brands", "Competitors"

_LIGHT = {
    "mine": "#257de0",
    "others": "#a9a9a9",
    "bad": "#ec4647",
    "surface": "#ffffff",
    "ink": "#191919",
    "soft": "#666666",
    "grid": "#e7e7e7",
    "axis": "#c2c2c2",
}
_DARK = {
    "mine": "#338ced",
    "others": "#7d7d7d",
    "bad": "#eb6263",
    "surface": "#191919",
    "ink": "#efefef",
    "soft": "#9c9c9c",
    "grid": "#303030",
    "axis": "#474747",
}


# Labels show exact figures. The ticks along an axis are round, so they need fewer digits.
_TICKS = {"$,.3s": "$~s", ",.3s": "~s", "+.1%": "~%", "+.1f": "~g", ".0%": "~%"}


def ink() -> dict[str, str]:
    return _DARK if st.context.theme.type == "dark" else _LIGHT


def show(chart: alt.Chart) -> None:
    c = ink()
    chart = (
        chart.configure(background="transparent", font="system-ui, 'Segoe UI', sans-serif")
        .configure_view(strokeWidth=0)
        .configure_axis(
            gridColor=c["grid"],
            domainColor=c["axis"],
            tickColor=c["axis"],
            labelColor=c["soft"],
            titleColor=c["soft"],
            titleFontWeight="normal",
            labelLimit=320,
        )
        .configure_legend(labelColor=c["soft"], title=None, orient="top", symbolType="circle")
    )
    # theme=None keeps Streamlit from replacing the colours above.
    st.altair_chart(chart, theme=None, width="stretch")


def bars(
    frame: pd.DataFrame,
    label: str,
    value: str,
    title: str,
    number: str,
    group: str = "group",
    domain: tuple[str, str] = (MINE, OTHERS),
    colours: tuple[str, str] = ("mine", "others"),
    tooltip: list[alt.Tooltip] | None = None,
    legend: bool = True,
    at_least: float = 0,
    largest_first: bool = True,
) -> alt.Chart:
    """Horizontal bars in order of size, with the value at the end of each bar.

    `at_least` is the shortest scale, so that tiny differences don't fill the whole width.
    """
    c = ink()
    order = frame.sort_values(value, ascending=not largest_first)[label].tolist()
    low, high = min(frame[value].min(), 0), max(frame[value].max(), 0)
    if low < 0:
        low = min(low, -at_least)
    if high > 0:
        high = max(high, at_least)
    room = (high - low or 1) * 0.14  # Space for the labels beyond the longest bars.
    base = alt.Chart(frame).encode(
        y=alt.Y(f"{label}:N", sort=order, title=None).axis(
            ticks=False, domain=False, labelPadding=8
        ),
        x=alt.X(
            f"{value}:Q",
            title=title,
            scale=alt.Scale(domain=[low - room if low < 0 else 0, high + room if high > 0 else 0]),
        ).axis(format=_TICKS.get(number, number), tickCount=5),
        tooltip=tooltip or [f"{label}:N", alt.Tooltip(f"{value}:Q", title=title, format=number)],
    )
    marks = base.mark_bar(size=16, cornerRadiusEnd=4).encode(
        color=alt.Color(f"{group}:N")
        .scale(domain=list(domain), range=[c[n] for n in colours])
        .legend(alt.Undefined if legend else None)
    )
    text = {"baseline": "middle", "color": c["ink"], "fontSize": 12}
    right = base.transform_filter(alt.datum[value] >= 0).mark_text(align="left", dx=5, **text)
    left = base.transform_filter(alt.datum[value] < 0).mark_text(align="right", dx=-5, **text)
    labels = alt.Text(f"{value}:Q", format=number)
    zero = alt.Chart(pd.DataFrame({"x": [0]})).mark_rule(color=c["axis"]).encode(x="x:Q")
    return (marks + zero + right.encode(text=labels) + left.encode(text=labels)).properties(
        height=alt.Step(27)
    )


def highlighted_lines(
    frame: pd.DataFrame, x: str, value: str, name: str, chosen: str, title: str, number: str
) -> alt.LayerChart:
    """One brand in colour with its name at the end, and the others in grey behind it."""
    c = ink()
    one = frame[frame[name] == chosen]
    nearest = alt.selection_point(
        nearest=True, on="pointerover", fields=[x], empty=False, clear="pointerout"
    )
    horizontal = alt.X(f"{x}:T", title=None).axis(format="%b %Y", grid=False, tickCount=8)
    vertical = alt.Y(f"{value}:Q", title=title).axis(format=number, domain=False, tickCount=5)
    others = (
        alt.Chart(frame[frame[name] != chosen])
        .mark_line(strokeWidth=1.5, color=c["others"], opacity=0.45)
        .encode(horizontal, vertical, detail=f"{name}:N", tooltip=[f"{name}:N"])
    )
    main = alt.Chart(one).encode(horizontal, vertical)
    line = main.mark_line(strokeWidth=2.5, color=c["mine"], strokeCap="round", strokeJoin="round")
    points = main.mark_point(
        filled=True, size=70, color=c["mine"], stroke=c["surface"], strokeWidth=2
    ).encode(
        opacity=alt.condition(nearest, alt.value(1), alt.value(0)),
        tooltip=[
            alt.Tooltip(f"{name}:N", title="Brand"),
            alt.Tooltip(f"{x}:T", title="Month", format="%B %Y"),
            alt.Tooltip(f"{value}:Q", title=title, format=number),
        ],
    )
    end = (
        alt.Chart(one.tail(1))
        .mark_text(align="left", dx=8, color=c["ink"], fontWeight="bold", fontSize=12)
        .encode(horizontal, vertical, text=f"{name}:N")
    )
    return (others + line + points.add_params(nearest) + end).properties(
        height=340, padding={"right": 90, "left": 5, "top": 10, "bottom": 5}
    )


def line(frame: pd.DataFrame, x: str, value: str, title: str, number: str) -> alt.LayerChart:
    c = ink()
    base = alt.Chart(frame).encode(
        alt.X(f"{x}:T", title=None).axis(format="%b %Y", grid=False, tickCount=8),
        alt.Y(f"{value}:Q", title=title).axis(format=number, domain=False, tickCount=4),
        tooltip=[
            alt.Tooltip(f"{x}:T", title="Month", format="%B %Y"),
            alt.Tooltip(f"{value}:Q", title=title, format=number),
        ],
    )
    dots = base.mark_point(
        filled=True, size=64, color=c["mine"], stroke=c["surface"], strokeWidth=2, opacity=1
    )
    return (base.mark_line(strokeWidth=2, color=c["mine"]) + dots).properties(height=240)
