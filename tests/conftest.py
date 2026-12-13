import os

import boto3
import pytest
from moto import mock_aws

os.environ.update(
    AWS_DEFAULT_REGION="eu-central-1",
    AWS_ACCESS_KEY_ID="testing",
    AWS_SECRET_ACCESS_KEY="testing",
    TABLE_NAME="receipts-test",
    BUCKET_NAME="receipts-test-bucket",
)

from receipts import api, processor, store


@pytest.fixture
def aws():
    """Fake S3 and DynamoDB (moto) with the same table and bucket as the SAM template."""
    with mock_aws():
        for cached in (store.table, api.s3, processor.textract):
            cached.cache_clear()
        boto3.client("dynamodb").create_table(
            TableName="receipts-test",
            BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
            ],
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
        )
        s3 = boto3.client("s3")
        s3.create_bucket(
            Bucket="receipts-test-bucket", CreateBucketConfiguration={"LocationConstraint": "eu-central-1"}
        )
        yield s3
        for cached in (store.table, api.s3, processor.textract):
            cached.cache_clear()


def http(
    route: str,
    user: str | None = "user-1",
    body: str | None = None,
    path: dict | None = None,
    query: dict | None = None,
) -> dict:
    """An API Gateway HTTP API (payload 2.0) event, as Lambda receives it after the JWT authorizer."""
    ctx = {"authorizer": {"jwt": {"claims": {"sub": user}}}} if user else {}
    return {
        "routeKey": route,
        "requestContext": ctx,
        "body": body,
        "pathParameters": path,
        "queryStringParameters": query,
    }


def s3_event(key: str, size: int = 1000) -> dict:
    return {"Records": [{"s3": {"bucket": {"name": "receipts-test-bucket"}, "object": {"key": key, "size": size}}}]}
