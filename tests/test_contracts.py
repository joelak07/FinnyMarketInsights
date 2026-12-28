from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from fastavro import parse_schema

from finny import contracts

GOOD = {
    "event_id": "a1",
    "event_time": datetime(2026, 9, 1, tzinfo=UTC),
    "receipt_id": "20260901-1",
    "store_id": "S001",
    "product_id": "P00001",
    "line_type": "sale",
    "quantity": 1,
    "unit_price": Decimal("5.00"),
    "on_promotion": False,
    "currency": "USD",
}


def test_a_valid_record_passes(loaded):
    assert loaded["sales_line"].violations(GOOD) == []


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"unit_price": Decimal("0")}, "unit_price: must be above 0"),
        ({"quantity": 0}, "quantity: below 1"),
        ({"quantity": True}, "quantity: expected integer"),
        ({"line_type": "swap"}, "line_type: breaks line_type_known"),
        ({"product_id": "P1"}, "product_id: breaks product_id_format"),
        ({"currency": "EUR"}, "currency: breaks currency_is_usd"),
        ({"event_time": None}, "event_time: missing"),
        ({"cashier": "x"}, "cashier: not in the contract"),
    ],
)
def test_a_broken_record_says_why(loaded, change, reason):
    assert loaded["sales_line"].violations(GOOD | change) == [reason]


def test_every_contract_has_a_key_and_valid_avro(loaded):
    assert set(loaded) == {
        "sales_line",
        "product_review",
        "price_change",
        "product_list",
        "store_list",
    }
    for contract in loaded.values():
        assert contract.key
        parse_schema(contract.avro_schema)
        assert all(field["description"] for field in contract.fields)


def test_every_simulated_record_meets_its_contract(market, loaded):
    # The first day sets all prices, and the other includes a promotion change.
    for day in (date(2025, 1, 1), date(2026, 9, 14)):
        events = market.day(day)
        tables = {
            "sales_line": events.sales,
            "product_review": events.reviews,
            "price_change": events.prices,
            "product_list": market.product_list(day),
            "store_list": market.store_list(),
        }
        for name, table in tables.items():
            assert table.num_rows > 0
            assert [v for r in table.to_pylist() for v in loaded[name].violations(r)] == []


def test_dbt_sources_are_up_to_date(loaded):
    """If this fails, run: uv run finny dbt-sources"""
    path = Path(__file__).parent.parent / "dbt" / "models" / "sources.yml"
    assert path.read_text(encoding="utf-8") == contracts.dbt_sources(loaded)


def test_every_topic_gives_its_delay_and_its_reasons(loaded):
    assert {c.name: c.latency_seconds for c in loaded.values() if c.is_topic}
    for contract in loaded.values():
        assert len(set(contract.reasons)) == len(contract.reasons)
        # Each reason shown on the dashboard must be one that the checks can give.
        for reason in contract.reasons:
            assert reason.replace("'", "''") in contract.spark_violations("record")
