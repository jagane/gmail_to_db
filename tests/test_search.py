from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from mail_archive.search import MailRepository, SearchOptions, _rows, expand_product_terms


class FakeCursor:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        self.calls.append((sql, params))

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else None


class FakeConnection:
    def __init__(self, rows):
        self.cursor_value = FakeCursor(rows)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def cursor(self):
        return self.cursor_value


class FakeRepository(MailRepository):
    def __init__(self, rows):
        super().__init__("postgresql:///unused")
        self.connection = FakeConnection(rows)

    def _connect(self):
        return self.connection


def test_product_expansion_corrects_dishwasher_typo():
    assert expand_product_terms("diswasher") == ("dishwasher", "dish washer", "diswasher")


def test_empty_product_is_rejected():
    with pytest.raises(ValueError):
        expand_product_terms("  ")


def test_limits_are_bounded():
    assert SearchOptions(limit=0).bounded_limit() == 1
    assert SearchOptions(limit=10_000).bounded_limit() == 100


def test_rows_serialize_dates_and_decimals():
    result = _rows([{"when": datetime(2020, 1, 2, tzinfo=timezone.utc), "score": Decimal("0.75")}])
    assert result == [{"when": "2020-01-02T00:00:00+00:00", "score": 0.75}]


def test_search_uses_parameters_and_read_only_transaction():
    repo = FakeRepository([{
        "message_id": 1, "sent_at": date(2020, 1, 2), "subject": "Receipt",
        "snippet": "Dishwasher", "sender": "store@example.com", "attachment_names": [],
        "score": Decimal("0.8"), "matched_on": "message",
    }])
    rows = repo.search_mail("dishwasher receipt", SearchOptions(limit=500))
    assert rows[0]["sent_at"] == "2020-01-02"
    calls = repo.connection.cursor_value.calls
    assert calls[0][0] == "SET TRANSACTION READ ONLY"
    assert calls[-1][1]["query"] == "dishwasher receipt"
    assert calls[-1][1]["limit"] == 100


def test_receipts_partition_confirmed_and_possible():
    repo = FakeRepository([
        {"message_id": 1, "confirmed": True, "score": Decimal("1.0")},
        {"message_id": 2, "confirmed": False, "score": Decimal("0.4")},
    ])
    result = repo.find_purchase_receipts("diswasher", SearchOptions())
    assert [x["message_id"] for x in result["confirmed"]] == [1]
    assert [x["message_id"] for x in result["possible"]] == [2]
    assert result["searched_product_terms"][0] == "dishwasher"
