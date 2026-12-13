"""Shapes taken from real AnalyzeExpense responses, trimmed to the parts the parser reads."""


def field(kind: str, text: str, confidence: float = 99.0, currency: str | None = None) -> dict:
    f = {"Type": {"Text": kind, "Confidence": 99.0}, "ValueDetection": {"Text": text, "Confidence": confidence}}
    if currency:
        f["Currency"] = {"Code": currency}
    return f


def item(desc: str, price: str, qty: str | None = None) -> dict:
    fields = [field("ITEM", desc), field("PRICE", price)]
    if qty:
        fields.append(field("QUANTITY", qty))
    return {"LineItemExpenseFields": fields}


SPAR_RECEIPT = {
    "ExpenseDocuments": [
        {
            "SummaryFields": [
                field("VENDOR_NAME", "SPAR  Malta", 97.1),
                field("ADDRESS", "Triq il-Kbira, Mosta"),
                field("INVOICE_RECEIPT_DATE", "12/11/2026 18:42", 96.5),
                field("SUBTOTAL", "3.25"),
                field("TAX", "0.14"),
                field("TOTAL", "€3.39", 98.8, currency="EUR"),
                field("TOTAL", "5.00", 41.0),  # cash tendered, misread as a total with low confidence
            ],
            "LineItemGroups": [{"LineItems": [item("Milk 1L", "1.15"), item("Bread", "2.10", "1")]}],
        }
    ]
}
