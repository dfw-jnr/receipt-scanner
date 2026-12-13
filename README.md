# Receipt Scanner (serverless, AWS)

[![CI](https://github.com/dfw-jnr/receipt-scanner/actions/workflows/ci.yml/badge.svg)](https://github.com/dfw-jnr/receipt-scanner/actions/workflows/ci.yml)
![Python 3.13](https://img.shields.io/badge/python-3.13-3776ab)
![AWS SAM](https://img.shields.io/badge/IaC-AWS%20SAM-ff9900)

Snap a photo of a till receipt and get back the merchant, date, total, VAT and line items as JSON.
The whole backend is serverless and defined as code in one [`template.yaml`](template.yaml):
nothing runs (or costs money) while nobody is using it.

## Architecture

```mermaid
flowchart LR
    U([Client app]) -- 1. sign in --> C[Cognito user pool]
    U -- 2. POST /receipts (JWT) --> A[HTTP API]
    A --> F1[Lambda: api]
    F1 -- pending record --> D[(DynamoDB)]
    F1 -- presigned PUT URL --> U
    U -- 3. upload image directly --> S3[(S3 bucket<br/>private, encrypted)]
    S3 -- 4. ObjectCreated event --> F2[Lambda: processor]
    F2 -- AnalyzeExpense --> T[Amazon Textract]
    F2 -- parsed receipt --> D
    F2 -. after 2 retries .-> Q[[SQS dead-letter queue]] -.-> CW[CloudWatch alarm]
    U -- 5. GET /receipts/:id --> A
```

Design choices worth calling out:

- **Uploads never pass through Lambda.** The API hands out a 5-minute presigned S3 URL, so images up to 5 MB
  go straight to S3. Lambda's 6 MB payload limit and per-ms billing never come into it.
- **Event-driven processing.** S3 triggers the processor asynchronously; Textract errors that are worth retrying
  (throttling, timeouts) are re-raised so Lambda retries, unreadable files are marked `FAILED`, and anything that
  still fails lands in a dead-letter queue with an alarm on it.
- **Idempotent.** S3 can deliver the same event twice. The result is written with a DynamoDB condition
  (`status <> PROCESSED`), so a duplicate is skipped instead of overwriting or double-counting.
- **Per-user isolation by design.** The user id comes only from the verified Cognito JWT (`sub` claim), and it is
  the DynamoDB partition key and the S3 key prefix. One user cannot address another user's receipts; tests prove it.
- **Single-table DynamoDB.** `pk = USER#<sub>`, `sk = RECEIPT#<id>`, where ids start with a millisecond timestamp,
  so "newest first" is a plain `Query` with `ScanIndexForward=false` and cursor paging, no scans.
- **Least privilege.** Each function gets only the table/bucket actions it uses. The bucket blocks public access,
  enforces TLS, encrypts at rest and expires uploads after a year. DynamoDB has point-in-time recovery.
- **Observability.** JSON structured logs, X-Ray tracing, an alarm on the dead-letter queue.

## API

All routes need `Authorization: Bearer <Cognito ID token>`.

| Method & path | What it does |
| --- | --- |
| `POST /receipts` | Body `{"contentType": "image/jpeg" \| "image/png" \| "application/pdf", "size": <bytes>}`. Creates a `PENDING` receipt and returns `{receiptId, uploadUrl, headers, expiresIn}`. PUT the file to `uploadUrl` with those headers. |
| `GET /receipts?limit=20&cursor=…` | Your receipts, newest first, with `nextCursor`. |
| `GET /receipts/{id}` | One receipt: `status` (`PENDING` / `PROCESSED` / `FAILED`), merchant, date, `totalCents`, `taxCents`, currency, line items, Textract confidence, and a short-lived `imageUrl`. |
| `DELETE /receipts/{id}` | Deletes the record and the image. |
| `GET /summary?month=2026-12` | Spending for a month: count, totals per currency, top merchants. |

Money is always an integer number of cents. Dates are ISO `YYYY-MM-DD`, read day-first (`12/11/2026` is
12 November), as receipts are printed in Malta and the EU.

Example result:

```json
{
  "receiptId": "0193b8a1c2d4a1b2c3d4",
  "status": "PROCESSED",
  "merchant": "SPAR Malta",
  "date": "2026-11-12",
  "totalCents": 339,
  "taxCents": 14,
  "currency": "EUR",
  "lineItems": [
    { "description": "Milk 1L", "amount_cents": 115, "quantity": null },
    { "description": "Bread", "amount_cents": 210, "quantity": "1" }
  ],
  "confidence": { "merchant": 97.1, "date": 96.5, "total": 98.8 }
}
```

## Project layout

```
template.yaml            SAM template: Cognito, HTTP API, 2 Lambdas, S3, DynamoDB, SQS DLQ, alarm
src/receipts/api.py      HTTP routes (validation, presigned URLs, listing, summary)
src/receipts/processor.py  S3 event -> Textract AnalyzeExpense -> DynamoDB
src/receipts/parsing.py  Pure functions turning Textract output into a clean receipt
src/receipts/store.py    DynamoDB access (conditional writes, paging)
tests/                   pytest + moto (fake S3/DynamoDB) + a Textract stub
events/                  Sample events for `sam local invoke`
```

## Run the tests (no AWS account needed)

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
pytest --cov          # 37 tests, ~96% coverage
ruff check . && cfn-lint template.yaml
```

S3 and DynamoDB are emulated in memory by [moto](https://github.com/getmoto/moto). Textract is replaced by a stub
that returns responses shaped like real `AnalyzeExpense` output, including a misleading low-confidence "TOTAL"
(cash tendered) that the parser must ignore.

## Deploy to your own AWS account

You need the [AWS CLI](https://aws.amazon.com/cli/) and [SAM CLI](https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/install-sam-cli.html), signed in to an account.
Pick a region where Textract is available (for example `eu-central-1`, Frankfurt).

```bash
sam build
sam deploy --guided --stack-name receipt-scanner --region eu-central-1
```

Then try it end to end:

```bash
# outputs: ApiUrl, UserPoolId, UserPoolClientId
aws cloudformation describe-stacks --stack-name receipt-scanner --query "Stacks[0].Outputs"

aws cognito-idp sign-up --client-id <ClientId> --username you@example.com --password '<a password>'
aws cognito-idp admin-confirm-sign-up --user-pool-id <UserPoolId> --username you@example.com
TOKEN=$(aws cognito-idp initiate-auth --client-id <ClientId> --auth-flow USER_PASSWORD_AUTH \
  --auth-parameters USERNAME=you@example.com,PASSWORD='<a password>' \
  --query AuthenticationResult.IdToken --output text)

curl -s -X POST "$API/receipts" -H "Authorization: Bearer $TOKEN" \
  -d '{"contentType":"image/jpeg","size":'"$(stat -c%s receipt.jpg)"'}'      # -> uploadUrl, receiptId
curl -s -X PUT -H "Content-Type: image/jpeg" --upload-file receipt.jpg "<uploadUrl>"
sleep 5 && curl -s "$API/receipts/<receiptId>" -H "Authorization: Bearer $TOKEN"
```

Remove everything again with `sam delete --stack-name receipt-scanner` (empty the bucket first).

There is also a manual [Deploy workflow](.github/workflows/deploy.yml) that deploys from GitHub Actions using
OIDC (an IAM role in a repository secret, no stored access keys).

### Cost

At personal-project volume this sits inside or close to the AWS free tier: Lambda, HTTP API, DynamoDB on-demand,
S3 and Cognito cost nothing or cents when idle. Textract `AnalyzeExpense` is the only real cost, roughly
$0.01 per page after its free trial, so 100 receipts a month is about $1. Check current pricing for your region.

## Licence

MIT
