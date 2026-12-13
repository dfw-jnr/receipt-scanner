import json
from urllib.parse import parse_qs, urlparse

from receipts import api, store

from conftest import http


def call(*args, **kwargs):
    res = api.handler(http(*args, **kwargs), None)
    return res["statusCode"], (json.loads(res["body"]) if res["body"] else None)


def start(aws, content_type="image/jpeg", size=120_000, user="user-1"):
    return call("POST /receipts", user=user, body=json.dumps({"contentType": content_type, "size": size}))


def test_requires_a_signed_in_user(aws):
    assert call("GET /receipts", user=None)[0] == 401


def test_start_upload_returns_presigned_put_and_pending_record(aws):
    status, body = start(aws)
    assert status == 201
    url = urlparse(body["uploadUrl"])
    assert url.path == f"/uploads/user-1/{body['receiptId']}.jpg"
    assert "X-Amz-Signature" in parse_qs(url.query)
    assert body["headers"] == {"Content-Type": "image/jpeg"}

    _, receipt = call("GET /receipts/{id}", path={"id": body["receiptId"]})
    assert receipt["status"] == "PENDING"


def test_start_upload_validation(aws):
    assert start(aws, content_type="image/gif")[1]["error"] == "unsupported_type"
    assert start(aws, size=6 * 1024 * 1024)[1]["error"] == "invalid_size"
    assert start(aws, size=0)[1]["error"] == "invalid_size"
    assert call("POST /receipts", body="{not json")[1]["error"] == "invalid_json"


def test_users_only_see_their_own_receipts(aws):
    _, mine = start(aws, user="alice")
    assert call("GET /receipts/{id}", user="bob", path={"id": mine["receiptId"]})[0] == 404
    assert call("GET /receipts", user="bob")[1]["items"] == []
    assert call("DELETE /receipts/{id}", user="bob", path={"id": mine["receiptId"]})[0] == 404
    assert call("GET /receipts/{id}", user="alice", path={"id": mine["receiptId"]})[0] == 200


def test_list_is_newest_first_with_cursor_paging(aws):
    ids = [start(aws)[1]["receiptId"] for _ in range(3)]
    _, page1 = call("GET /receipts", query={"limit": "2"})
    assert [r["receiptId"] for r in page1["items"]] == ids[::-1][:2]
    _, page2 = call("GET /receipts", query={"limit": "2", "cursor": page1["nextCursor"]})
    assert [r["receiptId"] for r in page2["items"]] == [ids[0]]
    assert page2["nextCursor"] is None
    assert call("GET /receipts", query={"cursor": "../../etc"})[1]["error"] == "invalid_cursor"


def test_get_includes_short_lived_image_link(aws):
    _, created = start(aws)
    _, receipt = call("GET /receipts/{id}", path={"id": created["receiptId"]})
    assert "X-Amz-Expires=300" in receipt["imageUrl"]
    assert call("GET /receipts/{id}", path={"id": "nope"})[0] == 404


def test_delete_removes_record_and_image(aws):
    _, created = start(aws)
    key = f"uploads/user-1/{created['receiptId']}.jpg"
    aws.put_object(Bucket="receipts-test-bucket", Key=key, Body=b"img")
    assert call("DELETE /receipts/{id}", path={"id": created["receiptId"]})[0] == 204
    assert aws.list_objects_v2(Bucket="receipts-test-bucket").get("KeyCount") == 0
    assert call("GET /receipts/{id}", path={"id": created["receiptId"]})[0] == 404


def test_month_summary_totals_processed_receipts(aws):
    for merchant, day, total in [
        ("Lidl", "2026-12-02", 4510),
        ("Lidl", "2026-12-09", 2000),
        ("Wolt", "2026-12-05", 1890),
        ("Lidl", "2026-11-30", 999),
    ]:
        _, created = start(aws)
        store.save_result(
            "user-1",
            created["receiptId"],
            {"merchant": merchant, "date": day, "total_cents": total, "currency": "EUR"},
            "now",
        )
    start(aws)  # still pending: not counted

    status, summary = call("GET /summary", query={"month": "2026-12"})
    assert status == 200
    assert summary["receipts"] == 3
    assert summary["totals"] == [{"currency": "EUR", "totalCents": 8400}]
    assert summary["topMerchants"][0] == {"merchant": "Lidl", "totalCents": 6510}
    assert call("GET /summary", query={"month": "2026-13"})[0] == 400


def test_unknown_route(aws):
    assert call("PATCH /receipts")[0] == 404
