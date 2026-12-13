"""Turn Amazon Textract AnalyzeExpense output into a clean receipt record.

Textract returns every field as text with a confidence score. This module picks the
fields we need, converts amounts to integer cents and dates to ISO format, and keeps
the confidence so the client can flag fields worth double-checking.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from typing import Any

CURRENCY_SYMBOLS = {"€": "EUR", "$": "USD", "£": "GBP"}
DATE_FORMATS = (
    "%d/%m/%Y",
    "%d/%m/%y",
    "%d-%m-%Y",
    "%d.%m.%Y",
    "%d.%m.%y",
    "%Y-%m-%d",
    "%d %b %Y",
    "%d %B %Y",
    "%b %d, %Y",
    "%B %d, %Y",
    "%d-%b-%Y",
)


@dataclass
class LineItem:
    description: str
    amount_cents: int | None
    quantity: str | None = None


@dataclass
class ParsedReceipt:
    merchant: str | None = None
    date: str | None = None
    total_cents: int | None = None
    tax_cents: int | None = None
    currency: str | None = None
    line_items: list[LineItem] = field(default_factory=list)
    confidence: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def parse_amount(text: str | None) -> int | None:
    """'€1.234,50' -> 123450, '12.30' -> 1230, '(4.20)' -> -420. None if there is no amount."""
    if not text:
        return None
    negative = text.strip().startswith(("(", "-")) or text.strip().endswith("-")
    digits = re.sub(r"[^\d.,]", "", text)
    if not re.search(r"\d", digits):
        return None
    last_dot, last_comma = digits.rfind("."), digits.rfind(",")
    decimal_sep = None
    if last_dot >= 0 and last_comma >= 0:
        decimal_sep = "." if last_dot > last_comma else ","
    elif last_dot >= 0 or last_comma >= 0:
        sep = "." if last_dot >= 0 else ","
        pos = max(last_dot, last_comma)
        # A single separator followed by exactly two digits is a decimal point (receipts always show cents).
        if digits.count(sep) == 1 and len(digits) - pos - 1 in (1, 2):
            decimal_sep = sep
    if decimal_sep:
        whole, _, frac = digits.rpartition(decimal_sep)
        whole = re.sub(r"[.,]", "", whole) or "0"
        cents = int(whole) * 100 + int(frac.ljust(2, "0")[:2])
    else:
        cents = int(re.sub(r"[.,]", "", digits)) * 100
    return -cents if negative else cents


def parse_date(text: str | None) -> str | None:
    """Receipt dates in the formats used in Malta and the EU (day first) to ISO 8601."""
    if not text:
        return None
    cleaned = re.sub(r"\s+", " ", text.strip())
    candidate = re.search(
        r"\d{1,4}[/.\-]\d{1,2}[/.\-]\d{2,4}|\d{1,2} [A-Za-z]{3,9} \d{4}|[A-Za-z]{3,9} \d{1,2}, \d{4}", cleaned
    )
    if candidate:
        cleaned = candidate.group(0)
    for fmt in DATE_FORMATS:
        try:
            parsed = datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
        if date(2000, 1, 1) <= parsed <= date(2100, 1, 1):
            return parsed.isoformat()
    return None


def detect_currency(field_: dict[str, Any]) -> str | None:
    code = (field_.get("Currency") or {}).get("Code")
    if code:
        return code.upper()
    text = (field_.get("ValueDetection") or {}).get("Text", "")
    for symbol, iso in CURRENCY_SYMBOLS.items():
        if symbol in text:
            return iso
    match = re.search(r"\b(EUR|USD|GBP)\b", text.upper())
    return match.group(1) if match else None


def _fields(summary_fields: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Best field of each type: the one Textract is most confident about."""
    best: dict[str, dict[str, Any]] = {}
    for f in summary_fields:
        kind = (f.get("Type") or {}).get("Text")
        if not kind:
            continue
        conf = (f.get("ValueDetection") or {}).get("Confidence", 0)
        if kind not in best or conf > (best[kind].get("ValueDetection") or {}).get("Confidence", 0):
            best[kind] = f
    return best


def parse_expense(response: dict[str, Any]) -> ParsedReceipt:
    """Read the first expense document of an AnalyzeExpense response."""
    receipt = ParsedReceipt()
    documents = response.get("ExpenseDocuments") or []
    if not documents:
        return receipt
    doc = documents[0]
    fields = _fields(doc.get("SummaryFields") or [])

    def text(kind: str) -> str | None:
        return (fields.get(kind, {}).get("ValueDetection") or {}).get("Text")

    def remember(name: str, kind: str) -> None:
        conf = (fields.get(kind, {}).get("ValueDetection") or {}).get("Confidence")
        if conf is not None:
            receipt.confidence[name] = round(conf, 1)

    merchant_kind = "VENDOR_NAME" if "VENDOR_NAME" in fields else "NAME"
    if text(merchant_kind):
        receipt.merchant = re.sub(r"\s+", " ", text(merchant_kind)).strip()[:80]
        remember("merchant", merchant_kind)

    for kind in ("INVOICE_RECEIPT_DATE", "ORDER_DATE", "DELIVERY_DATE"):
        if (parsed := parse_date(text(kind))) is not None:
            receipt.date = parsed
            remember("date", kind)
            break

    for kind in ("TOTAL", "AMOUNT_DUE", "AMOUNT_PAID", "SUBTOTAL"):
        if (amount := parse_amount(text(kind))) is not None:
            receipt.total_cents = amount
            receipt.currency = detect_currency(fields[kind])
            remember("total", kind)
            break

    receipt.tax_cents = parse_amount(text("TAX"))
    if receipt.currency is None:
        receipt.currency = next((c for f in fields.values() if (c := detect_currency(f))), None)

    for group in doc.get("LineItemGroups") or []:
        for item in group.get("LineItems") or []:
            item_fields = _fields(item.get("LineItemExpenseFields") or [])
            desc = (item_fields.get("ITEM", {}).get("ValueDetection") or {}).get("Text")
            if not desc:
                continue
            price = (item_fields.get("PRICE", {}).get("ValueDetection") or {}).get("Text")
            qty = (item_fields.get("QUANTITY", {}).get("ValueDetection") or {}).get("Text")
            receipt.line_items.append(
                LineItem(description=desc.strip()[:120], amount_cents=parse_amount(price), quantity=qty)
            )
    return receipt
