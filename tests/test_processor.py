import json

import pytest

from receipts import api, processor

from conftest import http, s3_event
from textract_samples import SPAR_RECEIPT


class FakeTextract:
    """Stands in for the Textract client (moto does not emulate AnalyzeExpense)."""

    class exceptions:
        class UnsupportedDocumentException(Exception):
            pass

        class InvalidS3ObjectException(Exception):
            pass

    def __init__(self, response=None, error=None):
        self.response, self.error, self.calls = response, error, []

    def analyze_expense(self, Document):
        self.calls.append(Document)
        if self.error:
            raise self.error
        return self.response


@pytest.fixture
def fake_textract(monkeypatch):
    def install(**kwargs):
        fake = FakeTextract(**kwargs)
        monkeypatch.setattr(processor, "textract", lambda: fake)
        return fake

    return install


def upload(aws):
    res = api.handler(http("POST /receipts", body=json.dumps({"contentType": "image/png", "size": 2000})), None)
    receipt_id = json.loads(res["body"])["receiptId"]
    return receipt_id, f"uploads/user-1/{receipt_id}.png"


def receipt(receipt_id):
    return json.loads(api.handler(http("GET /receipts/{id}", path={"id": receipt_id}), None)["body"])


def test_processes_upload_with_textract(aws, fake_textract):
    textract = fake_textract(response=SPAR_RECEIPT)
    receipt_id, key = upload(aws)

    assert processor.handler(s3_event(key), None) == {"processed": 1, "skipped": 0, "failed": 0}
    assert textract.calls == [{"S3Object": {"Bucket": "receipts-test-bucket", "Name": key}}]
    r = receipt(receipt_id)
    assert (r["status"], r["merchant"], r["date"], r["totalCents"], r["currency"]) == (
        "PROCESSED",
        "SPAR Malta",
        "2026-11-12",
        339,
        "EUR",
    )
    assert r["lineItems"][0] == {"description": "Milk 1L", "amount_cents": 115, "quantity": None}
    assert r["confidence"]["total"] == 98.8


def test_duplicate_s3_events_are_processed_once(aws, fake_textract):
    fake_textract(response=SPAR_RECEIPT)
    _, key = upload(aws)
    processor.handler(s3_event(key), None)
    assert processor.handler(s3_event(key), None) == {"processed": 0, "skipped": 1, "failed": 0}


def test_unreadable_file_is_marked_failed(aws, fake_textract):
    fake_textract(error=FakeTextract.exceptions.UnsupportedDocumentException("bad"))
    receipt_id, key = upload(aws)
    assert processor.handler(s3_event(key), None)["failed"] == 1
    r = receipt(receipt_id)
    assert r["status"] == "FAILED"
    assert "could not be read" in r["error"]


def test_too_large_and_foreign_keys(aws, fake_textract):
    textract = fake_textract(response=SPAR_RECEIPT)
    receipt_id, key = upload(aws)
    assert processor.handler(s3_event(key, size=6 * 1024 * 1024), None)["failed"] == 1
    assert receipt(receipt_id)["status"] == "FAILED"
    assert processor.handler(s3_event("other/thing.txt"), None)["skipped"] == 1
    assert textract.calls == []


def test_throttling_is_raised_so_lambda_retries(aws, fake_textract):
    fake_textract(error=RuntimeError("ThrottlingException"))
    _, key = upload(aws)
    with pytest.raises(RuntimeError):
        processor.handler(s3_event(key), None)


def test_url_encoded_keys_are_decoded(aws, fake_textract):
    fake_textract(response=SPAR_RECEIPT)
    receipt_id, key = upload(aws)
    encoded = key.replace("user-1", "user%2D1")
    assert processor.handler(s3_event(encoded), None)["processed"] == 1
    assert receipt(receipt_id)["status"] == "PROCESSED"
