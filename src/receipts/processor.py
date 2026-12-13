"""Runs when a photo lands in the bucket: read it with Textract and store the result."""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from functools import cache
from typing import Any
from urllib.parse import unquote_plus

import boto3

from . import store
from .parsing import parse_expense

log = logging.getLogger()
log.setLevel(logging.INFO)

KEY_PATTERN = re.compile(r"^uploads/(?P<user>[^/]+)/(?P<id>[0-9a-f]{20})\.(jpg|png|pdf)$")
MAX_BYTES = 5 * 1024 * 1024


@cache
def textract():
    return boto3.client("textract")


def handler(event: dict[str, Any], _context: Any) -> dict[str, int]:
    processed = skipped = failed = 0
    for record in event.get("Records", []):
        bucket = record["s3"]["bucket"]["name"]
        key = unquote_plus(record["s3"]["object"]["key"])
        size = record["s3"]["object"].get("size", 0)
        match = KEY_PATTERN.match(key)
        if not match:
            log.warning("Ignoring unexpected object %s", key)
            skipped += 1
            continue
        user_id, receipt_id = match["user"], match["id"]
        now = datetime.now(UTC).isoformat(timespec="seconds")
        if size > MAX_BYTES:
            store.mark_failed(user_id, receipt_id, "File is larger than 5 MB.", now)
            failed += 1
            continue
        try:
            response = textract().analyze_expense(Document={"S3Object": {"Bucket": bucket, "Name": key}})
        except textract().exceptions.UnsupportedDocumentException:
            store.mark_failed(user_id, receipt_id, "This file could not be read as a receipt.", now)
            failed += 1
            continue
        except textract().exceptions.InvalidS3ObjectException:
            store.mark_failed(user_id, receipt_id, "The upload could not be found.", now)
            failed += 1
            continue
        # Throttling and other errors are raised so Lambda retries the event.

        parsed = parse_expense(response).to_dict()
        if store.save_result(user_id, receipt_id, parsed, now):
            log.info(
                "Processed receipt %s: merchant=%s total=%s", receipt_id, parsed["merchant"], parsed["total_cents"]
            )
            processed += 1
        else:
            log.info("Receipt %s was already processed; skipping duplicate event", receipt_id)
            skipped += 1
    return {"processed": processed, "skipped": skipped, "failed": failed}
