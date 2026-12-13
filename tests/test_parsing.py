import pytest

from receipts.parsing import parse_amount, parse_date, parse_expense

from textract_samples import SPAR_RECEIPT, field


@pytest.mark.parametrize(
    ("text", "cents"),
    [
        ("€3.39", 339),
        ("3,39", 339),
        ("1.234,50", 123450),
        ("1,234.50", 123450),
        ("EUR 12", 1200),
        ("(4.20)", -420),
        ("12.5", 1250),
        ("1,234", 123400),
        ("", None),
        ("TOTAL", None),
        (None, None),
    ],
)
def test_parse_amount(text, cents):
    assert parse_amount(text) == cents


@pytest.mark.parametrize(
    ("text", "iso"),
    [
        ("12/11/2026 18:42", "2026-11-12"),
        ("12.11.26", "2026-11-12"),
        ("2026-11-12", "2026-11-12"),
        ("12 Nov 2026", "2026-11-12"),
        ("Nov 12, 2026", "2026-11-12"),
        ("31/02/2026", None),
        ("garbage", None),
        (None, None),
    ],
)
def test_parse_date_is_day_first(text, iso):
    assert parse_date(text) == iso


def test_parses_a_real_shaped_receipt():
    r = parse_expense(SPAR_RECEIPT)
    assert r.merchant == "SPAR Malta"
    assert r.date == "2026-11-12"
    assert r.total_cents == 339  # the confident TOTAL wins over the 41% one
    assert r.tax_cents == 14
    assert r.currency == "EUR"
    assert [(i.description, i.amount_cents) for i in r.line_items] == [("Milk 1L", 115), ("Bread", 210)]
    assert r.confidence == {"merchant": 97.1, "date": 96.5, "total": 98.8}


def test_falls_back_to_amount_due_and_symbol_currency():
    r = parse_expense(
        {"ExpenseDocuments": [{"SummaryFields": [field("NAME", "Cafe Cordina"), field("AMOUNT_DUE", "£7.20")]}]}
    )
    assert (r.merchant, r.total_cents, r.currency) == ("Cafe Cordina", 720, "GBP")


def test_empty_response_gives_empty_receipt():
    r = parse_expense({"ExpenseDocuments": []})
    assert r.merchant is None and r.total_cents is None and r.line_items == []
