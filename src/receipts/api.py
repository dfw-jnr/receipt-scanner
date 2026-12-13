"""HTTP API (API Gateway v2, payload 2.0) for the receipt scanner.

Routes
  POST   /receipts                 -> start an upload: returns a presigned S3 URL to PUT the photo to
  GET    /receipts                 -> list my receipts, newest first (?limit=&cursor=)
  GET    /receipts/{id}            -> one receipt with a short-lived link to the image
  DELETE /receipts/{id}            -> delete the receipt and its image
  GET    /summary?month=YYYY-MM    -> totals per currency and top merchants for a month

The user id comes from the Cognito JWT that API Gateway has already verified.
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections import Counter, defaultdict
from datetime import UTC, datetime
from functools import cache
from typing import Any

import boto3
from botocore.config import Config

from . import store

log = logging.getLogger()
log.setLevel(logging.INFO)

ALLOWED_TYPES = {"image/jpeg": "jpg", "image/png": "png", "application/pdf": "pdf"}
MAX_BYTES = 5 * 1024 * 1024  # Textract's synchronous limit for images
UPLOAD_URL_SECONDS = 300
VIEW_URL_SECONDS = 300
ID_PATTERN = re.compile(r"^[0-9a-f]{20}$")


@cache
def s3():
    return boto3.client("s3", config=Config(signature_version="s3v4"))


def _response(status: int, body: Any = None, headers: dict[str, str] | None = None) -> dict[str, Any]:
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json", **(headers or {})},
        "body": "" if body is None else json.dumps(body),
    }


def _error(status: int, code: str, message: str) -> dict[str, Any]:
    return _response(status, {"error": code, "message": message})


def _user_id(event: dict[str, Any]) -> str | None:
    claims = (((event.get("requestContext") or {}).get("authorizer") or {}).get("jwt") or {}).get("claims") or {}
    return claims.get("sub")


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def handler(event: dict[str, Any], _context: Any) -> dict[str, Any]:
    user_id = _user_id(event)
    if not user_id:
        return _error(401, "unauthorized", "Sign in first.")

    route = event.get("routeKey", "")
    params = event.get("pathParameters") or {}
    query = event.get("queryStringParameters") or {}
    try:
        match route:
            case "POST /receipts":
                return start_upload(user_id, event)
            case "GET /receipts":
                return list_receipts(user_id, query)
            case "GET /receipts/{id}":
                return get_receipt(user_id, params.get("id", ""))
            case "DELETE /receipts/{id}":
                return delete_receipt(user_id, params.get("id", ""))
            case "GET /summary":
                return month_summary(user_id, query.get("month"))
            case _:
                return _error(404, "not_found", f"No route {route}")
    except Exception:
        log.exception("Unhandled error on %s", route)
        return _error(500, "internal_error", "Something went wrong.")


def start_upload(user_id: str, event: dict[str, Any]) -> dict[str, Any]:
    try:
        body = json.loads(event.get("body") or "{}")
    except json.JSONDecodeError:
        return _error(400, "invalid_json", "Body must be JSON.")
    content_type = body.get("contentType")
    if content_type not in ALLOWED_TYPES:
        return _error(400, "unsupported_type", f"contentType must be one of {', '.join(ALLOWED_TYPES)}.")
    size = body.get("size")
    if not isinstance(size, int) or not 0 < size <= MAX_BYTES:
        return _error(400, "invalid_size", f"size must be the file size in bytes, at most {MAX_BYTES}.")

    receipt_id = store.new_receipt_id()
    key = f"uploads/{user_id}/{receipt_id}.{ALLOWED_TYPES[content_type]}"
    store.create_pending(user_id, receipt_id, key, content_type, _now())
    url = s3().generate_presigned_url(
        "put_object",
        Params={"Bucket": os.environ["BUCKET_NAME"], "Key": key, "ContentType": content_type},
        ExpiresIn=UPLOAD_URL_SECONDS,
    )
    return _response(
        201,
        {
            "receiptId": receipt_id,
            "uploadUrl": url,
            "method": "PUT",
            "headers": {"Content-Type": content_type},
            "expiresIn": UPLOAD_URL_SECONDS,
        },
        {"Location": f"/receipts/{receipt_id}"},
    )


def list_receipts(user_id: str, query: dict[str, str]) -> dict[str, Any]:
    try:
        limit = min(max(int(query.get("limit", "20")), 1), 100)
    except ValueError:
        return _error(400, "invalid_limit", "limit must be a number.")
    cursor = query.get("cursor")
    if cursor and not ID_PATTERN.match(cursor):
        return _error(400, "invalid_cursor", "cursor is not valid.")
    items, next_cursor = store.list_for_user(user_id, limit, cursor)
    return _response(200, {"items": [_public(i) for i in items], "nextCursor": next_cursor})


def get_receipt(user_id: str, receipt_id: str) -> dict[str, Any]:
    if not ID_PATTERN.match(receipt_id):
        return _error(404, "not_found", "Receipt not found.")
    item = store.get(user_id, receipt_id)
    if item is None:
        return _error(404, "not_found", "Receipt not found.")
    result = _public(item)
    result["imageUrl"] = s3().generate_presigned_url(
        "get_object",
        Params={"Bucket": os.environ["BUCKET_NAME"], "Key": item["object_key"]},
        ExpiresIn=VIEW_URL_SECONDS,
    )
    return _response(200, result)


def delete_receipt(user_id: str, receipt_id: str) -> dict[str, Any]:
    if not ID_PATTERN.match(receipt_id):
        return _error(404, "not_found", "Receipt not found.")
    old = store.delete(user_id, receipt_id)
    if old is None:
        return _error(404, "not_found", "Receipt not found.")
    s3().delete_object(Bucket=os.environ["BUCKET_NAME"], Key=old["object_key"])
    return _response(204)


def month_summary(user_id: str, month: str | None) -> dict[str, Any]:
    if not month or not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month):
        return _error(400, "invalid_month", "month must look like 2026-12.")
    totals: dict[str, int] = defaultdict(int)
    merchants: Counter[str] = Counter()
    count = 0
    cursor = None
    while True:
        items, cursor = store.list_for_user(user_id, 100, cursor)
        for item in items:
            if item.get("status") != store.STATUS_PROCESSED or not str(item.get("receipt_date") or "").startswith(
                month
            ):
                continue
            count += 1
            if item.get("total_cents") is not None:
                totals[item.get("currency") or "UNKNOWN"] += item["total_cents"]
            if item.get("merchant"):
                merchants[item["merchant"]] += item.get("total_cents") or 0
        if not cursor:
            break
    return _response(
        200,
        {
            "month": month,
            "receipts": count,
            "totals": [{"currency": c, "totalCents": t} for c, t in sorted(totals.items())],
            "topMerchants": [{"merchant": m, "totalCents": t} for m, t in merchants.most_common(5)],
        },
    )


def _public(item: dict[str, Any]) -> dict[str, Any]:
    """The fields a client sees, in camelCase."""
    parsed = item.get("parsed") or {}
    return {
        "receiptId": item["receipt_id"],
        "status": item["status"],
        "createdAt": item.get("created_at"),
        "processedAt": item.get("processed_at"),
        "merchant": item.get("merchant"),
        "date": item.get("receipt_date"),
        "totalCents": item.get("total_cents"),
        "currency": item.get("currency"),
        "taxCents": parsed.get("tax_cents"),
        "lineItems": parsed.get("line_items", []),
        "confidence": parsed.get("confidence", {}),
        "error": item.get("error"),
    }
