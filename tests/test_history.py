import json
from datetime import date

import pyarrow.parquet as pq

from finny.history import write_history


def test_double_delivery_repeats_ids_but_not_the_answer_key(market, tmp_path):
    write_history(market, tmp_path, date(2026, 8, 12), date(2026, 8, 13))
    sales = pq.read_table(
        tmp_path / "landing/sales_line/date=2026-08-12/part-0.parquet", partitioning=None
    )
    key = json.loads((tmp_path / "answer_key/history.json").read_text())
    unique = len(set(sales["event_id"].to_pylist()))
    assert unique == key["days"][0]["sales_lines"]
    assert sales.num_rows > unique * 1.1


def test_a_new_run_replaces_the_old_files(market, tmp_path):
    write_history(market, tmp_path, date(2025, 1, 1), date(2025, 1, 3))
    write_history(market, tmp_path, date(2025, 1, 2), date(2025, 1, 3))
    folders = [p.name for p in (tmp_path / "landing/sales_line").iterdir()]
    assert folders == ["date=2025-01-02"]
