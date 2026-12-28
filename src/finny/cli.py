"""The finny command."""

from __future__ import annotations

import argparse
import os
import signal
import sys
import time
from datetime import date, timedelta
from pathlib import Path

from finny import contracts, history, kafka, live
from finny.market import HISTORY_START, LIVE_START, RETAILERS, Market


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="finny", description=__doc__)
    parser.add_argument("--data", type=Path, default=Path(os.environ.get("FINNY_DATA", "data")))
    parser.add_argument("--seed", type=int, default=7)
    commands = parser.add_subparsers(dest="command", required=True)

    past = commands.add_parser("history", help="write the past as files, with the answer key")
    past.add_argument("--start", type=date.fromisoformat, default=HISTORY_START)
    past.add_argument("--end", type=date.fromisoformat, default=LIVE_START, help="not included")

    commands.add_parser("setup", help="create the Kafka topics and register the schemas")

    stream = commands.add_parser("live", help="publish live events to Kafka")
    stream.add_argument(
        "--speed", type=float, default=60, help="simulated seconds per real second; 0 is no limit"
    )
    stream.add_argument("--days", type=int, help="stop after this many simulated days")

    spark = commands.add_parser("stream", help="read Kafka into the lake with Spark")
    spark.add_argument("--once", action="store_true", help="stop when everything is read")
    spark.add_argument(
        "--crash-after",
        choices=["raw", "clean", "duplicates", "quarantine"],
        help="for demos: die in the middle of the first batch, just after writing this table",
    )

    for name, text in (
        ("load", "load new and changed files from the landing folder into the lake"),
        ("publish", "copy new and changed days from the lake to Postgres"),
    ):
        batch = commands.add_parser(name, help=text)
        batch.add_argument("--from", dest="start", type=_optional_date, help="also redo from here")
        batch.add_argument("--to", dest="end", type=_optional_date, help="up to and including here")

    commands.add_parser("dbt-sources", help="write dbt/models/sources.yml from the contracts")
    check = commands.add_parser("check", help="check that the lake lost and duplicated nothing")
    check.add_argument("--record", action="store_true", help="also keep the result in Postgres")

    commands.add_parser("index", help="index new review texts, so the assistant can search them")
    score = commands.add_parser("score", help="mark the assistant's answers to known questions")
    score.add_argument("questions", type=Path, nargs="?", default=Path("assistant/questions.yml"))
    score.add_argument("--output", type=Path, help="also write the result here, as Markdown")

    fault = commands.add_parser("inject", help="cause a problem on purpose")
    fault.add_argument(
        "fault", choices=["broken", "late", "unknown-product", "repeated-day", "breaking-schema"]
    )
    fault.add_argument("--count", type=int, default=20)
    fault.add_argument("--days-late", type=int, default=3)
    fault.add_argument("--retailer", choices=list(RETAILERS), default="R03")
    return parser


def _optional_date(text: str) -> date | None:
    """Airflow passes an empty text when no date was chosen."""
    return date.fromisoformat(text) if text else None


def main() -> None:
    args = _parser().parse_args()
    # Docker stops a container with SIGTERM. Treat it like Ctrl+C, so progress is saved.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        sys.exit(_run(args))
    except KeyboardInterrupt:
        print("Stopped. The next run continues from here.")


def _run(args: argparse.Namespace) -> int:
    if args.command == "history":
        return _history(args)
    if args.command == "setup":
        return _setup()
    if args.command == "live":
        publisher = kafka.Publisher(contracts.load_all())
        live.run(Market(args.seed), args.data, publisher, args.speed, args.days)
        return 0
    if args.command == "dbt-sources":
        text = contracts.dbt_sources(contracts.load_all())
        Path("dbt/models/sources.yml").write_text(text, encoding="utf-8", newline="\n")
        return 0
    if args.command in ("stream", "check", "load", "publish"):
        return _spark(args)
    if args.command in ("index", "score"):
        # Imported here because only the dashboard image can reach Postgres and the models.
        from finny.assistant import ollama, reviews, score

        if args.command == "score":
            return score.run(args.questions, args.output)
        reviews.index()
        ollama.warm_up()
        print("The assistant is ready")
        return 0
    return _inject(args)


def _spark(args: argparse.Namespace) -> int:
    # Imported here because only the Spark image has PySpark.
    from finny import files, lake, stream, warehouse

    loaded = contracts.load_all()
    if args.command in ("load", "publish") and bool(args.start) != bool(args.end):
        print("Give both --from and --to, or neither.", file=sys.stderr)
        return 2
    spark = lake.session()
    if args.command == "check":
        return lake.report(spark, loaded, warehouse.record_check if args.record else None)
    if args.command == "stream":
        stream.run(spark, loaded, args.once, args.crash_after)
    elif args.command == "load":
        files.load(spark, loaded, args.data / "landing", start=args.start, end=args.end)
    else:
        warehouse.publish(spark, loaded, args.start, args.end)
    return 0


def _history(args: argparse.Namespace) -> int:
    began = time.monotonic()
    key = history.write_history(Market(args.seed), args.data, args.start, args.end)
    lines = sum(day["sales_lines"] for day in key["days"])
    seconds = time.monotonic() - began
    print(f"Wrote {len(key['days'])} days and {lines:,} sales lines in {seconds:.0f} seconds.")
    return 0


def _setup() -> int:
    topics = [c for c in contracts.load_all().values() if c.is_topic]
    kafka.create_topics(topics)
    client = kafka.registry()
    for contract in topics:
        try:
            print(f"{contract.name}: schema {kafka.register(client, contract)}")
        except kafka.IncompatibleSchema as error:
            print(f"Refused. {error}", file=sys.stderr)
            return 1
    return 0


def _inject(args: argparse.Namespace) -> int:
    loaded = contracts.load_all()
    if args.fault == "breaking-schema":
        contract = loaded["sales_line"]
        try:
            kafka.register(kafka.registry(), contract, live.breaking_schema(contract))
        except kafka.IncompatibleSchema as error:
            print(f"The registry refused the change, as it should.\n{error}")
            return 0
        print("The registry accepted a breaking change. This is a bug.", file=sys.stderr)
        return 1

    today = live.Position.load(live.position_path(args.data)).day
    if today == LIVE_START and args.fault == "repeated-day":
        print("No live day has finished yet, so there is nothing to repeat.", file=sys.stderr)
        return 1
    market = Market(args.seed)
    yesterday = today - timedelta(days=1)
    if args.fault == "broken":
        day, items = today, live.broken_records(market, today, args.count)
    elif args.fault == "repeated-day":
        day, items = yesterday, live.repeated_day(market, yesterday, args.retailer)
    elif args.fault == "late":
        day = today - timedelta(days=args.days_late)
        items = live.new_sales(market, day, args.count)
    else:
        day, items = today, live.new_sales(market, today, args.count, product_id="P99999")

    publisher = kafka.Publisher(loaded)
    for item in items:
        publisher.send(item.topic, item.key, item.value)
    publisher.flush()
    live.log_injection(args.data, args.fault, day, items)
    print(f"Sent {len(items)} messages for {day}: {args.fault}.")
    return 0
