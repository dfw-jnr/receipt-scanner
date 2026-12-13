"""DynamoDB access. One table, partitioned by user so a user only ever reads their own receipts.

    pk = USER#<user id>          sk = RECEIPT#<receipt id>

Receipt ids are time-ordered (see new_receipt_id), so a query on pk returns the newest first
when read backwards, with no extra index.
"""

from __future__ import annotations

import os
import secrets
import time
from decimal import Decimal
from functools import cache
from typing import Any

import boto3
from boto3.dynamodb.conditions import Key

STATUS_PENDING = "PENDING"
STATUS_PROCESSED = "PROCESSED"
STATUS_FAILED = "FAILED"


@cache
def table():
    return boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])


def new_receipt_id(now: float | None = None) -> str:
    """12 hex chars of milliseconds since epoch + 8 random: sortable by time, safe to expose."""
    millis = int((now if now is not None else time.time()) * 1000)
    return f"{millis:012x}{secrets.token_hex(4)}"


def _keys(user_id: str, receipt_id: str) -> dict[str, str]:
    return {"pk": f"USER#{user_id}", "sk": f"RECEIPT#{receipt_id}"}


def _clean(item: dict[str, Any] | None) -> dict[str, Any] | None:
    """Drop key attributes and turn DynamoDB Decimals back into ints/floats for JSON."""
    if item is None:
        return None

    def convert(value: Any) -> Any:
        if isinstance(value, Decimal):
            return int(value) if value == value.to_integral_value() else float(value)
        if isinstance(value, list):
            return [convert(v) for v in value]
        if isinstance(value, dict):
            return {k: convert(v) for k, v in value.items()}
        return value

    return {k: convert(v) for k, v in item.items() if k not in ("pk", "sk")}


def _to_dynamo(value: Any) -> Any:
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, list):
        return [_to_dynamo(v) for v in value]
    if isinstance(value, dict):
        return {k: _to_dynamo(v) for k, v in value.items()}
    return value


def create_pending(user_id: str, receipt_id: str, object_key: str, content_type: str, now: str) -> None:
    table().put_item(
        Item={
            **_keys(user_id, receipt_id),
            "receipt_id": receipt_id,
            "user_id": user_id,
            "status": STATUS_PENDING,
            "object_key": object_key,
            "content_type": content_type,
            "created_at": now,
        },
        ConditionExpression="attribute_not_exists(pk)",
    )


def get(user_id: str, receipt_id: str) -> dict[str, Any] | None:
    return _clean(table().get_item(Key=_keys(user_id, receipt_id)).get("Item"))


def save_result(user_id: str, receipt_id: str, parsed: dict[str, Any], now: str) -> bool:
    """Store the parsed receipt. Returns False if it was already processed (S3 can deliver an event twice)."""
    try:
        table().update_item(
            Key=_keys(user_id, receipt_id),
            UpdateExpression=(
                "SET #s = :done, parsed = :parsed, processed_at = :now, #m = :merchant, #d = :date,"
                " total_cents = :total, currency = :cur REMOVE #e"
            ),
            ConditionExpression="attribute_exists(pk) AND #s <> :done",
            ExpressionAttributeNames={"#s": "status", "#m": "merchant", "#d": "receipt_date", "#e": "error"},
            ExpressionAttributeValues={
                ":done": STATUS_PROCESSED,
                ":parsed": _to_dynamo(parsed),
                ":now": now,
                ":merchant": parsed.get("merchant"),
                ":date": parsed.get("date"),
                ":total": parsed.get("total_cents"),
                ":cur": parsed.get("currency"),
            },
        )
        return True
    except table().meta.client.exceptions.ConditionalCheckFailedException:
        return False


def mark_failed(user_id: str, receipt_id: str, error: str, now: str) -> None:
    table().update_item(
        Key=_keys(user_id, receipt_id),
        UpdateExpression="SET #s = :failed, #e = :error, processed_at = :now",
        ConditionExpression="attribute_exists(pk)",
        ExpressionAttributeNames={"#s": "status", "#e": "error"},
        ExpressionAttributeValues={":failed": STATUS_FAILED, ":error": error[:500], ":now": now},
    )


def list_for_user(user_id: str, limit: int, cursor: str | None) -> tuple[list[dict[str, Any]], str | None]:
    kwargs: dict[str, Any] = {
        "KeyConditionExpression": Key("pk").eq(f"USER#{user_id}") & Key("sk").begins_with("RECEIPT#"),
        "ScanIndexForward": False,
        "Limit": limit,
    }
    if cursor:
        kwargs["ExclusiveStartKey"] = _keys(user_id, cursor)
    page = table().query(**kwargs)
    items = [_clean(i) for i in page.get("Items", [])]
    last = page.get("LastEvaluatedKey")
    return items, (last["sk"].removeprefix("RECEIPT#") if last else None)


def delete(user_id: str, receipt_id: str) -> dict[str, Any] | None:
    old = table().delete_item(Key=_keys(user_id, receipt_id), ReturnValues="ALL_OLD").get("Attributes")
    return _clean(old)
