# SiteCheck

Checks contractor bills against the paperwork behind them. Purchase orders, delivery
challans and RA (running account) bills arrive as photos or PDFs over WhatsApp. SiteCheck
reads them with OCR, extracts the structured data, and checks every billed number against
its evidence. Each finding points at the exact spot on the scan it came from.

```
WhatsApp webhook ─► inbox (dedupe + order) ─► OCR ─► extract ─► ledger per PO ─► verify ─► findings
   signed, retried       exactly once          CPU     values      PO, challans,     every number
   out of order          in timestamp order            + evidence  bills             linked to source
```

## What it checks

For each RA bill on a purchase order:

| Check | Example finding |
|---|---|
| Item is on the PO | `PLY-18MM is not on the purchase order` |
| Rate is not above the PO rate | `billed at 1,832.00, PO rate is 1,672.00` |
| Billed quantity is not more than the cited challans delivered | `billed 98.02, cited challans delivered 85.10` |
| qty × rate = line amount | `36.16 x 1,469.00 = 53,119.04, billed 56,119.04` |
| Lines add up to the bill total | `lines add up to …, bill total says …` |
| Every cited challan exists for this PO | `DC-4027 is not among the challans received` |
| No challan is billed twice | `DC-2369 was already billed in RA-01` |

Every finding carries the **evidence**: file, row and pixel box of each number it rests on,
with the OCR confidence. It also gets an **estimate of the money at risk**, so a reviewer
can check it in seconds and start with the biggest ones. A finding that rests on a number
read with low confidence is marked `check_reading` rather than `confirmed`. Example:
[`docs/sample_report.json`](docs/sample_report.json) for the scans in [`docs/samples/`](docs/samples).

## Reading the documents

OCR runs on CPU (RapidOCR, which runs PaddleOCR models in ONNX), so no GPU or paid API is
needed. Rows are rebuilt from word boxes with skew correction, and cells are assigned to
columns from the header positions. Values are cleaned for common OCR confusions: `O`/`0`
in numbers and references (`P0/26/773` → `PO/26/773`), lost spaces (`PONo:`), and
thousands separators. Item codes are snapped to the item master.

Any table cell read with confidence below 0.8 gets a second look: the cell is cropped,
upscaled 3× and read again. On the evaluation set this second read was the difference
between "839" and "658".

## WhatsApp intake: duplicates and ordering

Meta's webhook retries deliveries, so the same message can arrive twice, and messages are
not guaranteed to arrive in order. `sitecheck/intake.py` handles both:

- **Signature**: `X-Hub-Signature-256` is verified with HMAC-SHA256 over the raw body
  before anything is parsed.
- **Duplicates**: the WhatsApp message id (`wamid`) is the primary key of the inbox table,
  so a repeated delivery is an `INSERT OR IGNORE` no-op. A worker claims a message with a
  conditional `UPDATE … WHERE status='pending'`, so two workers cannot process it twice.
- **Order**: messages are released per sender in `(timestamp, id)` order, after a short
  hold window, so a message that arrives a few seconds late still slots into place.
- **Very late messages** (arriving after a newer one was already processed) are processed
  anyway and marked `late`. Verification is recomputed from all evidence for the PO, so a
  bill that arrives before its challan converges to the same result as in-order arrival.
- **Failures**: a failed media download is retried, then parked as `failed` instead of
  blocking the queue.
- The endpoint always answers 200 quickly, because a slow or failed response is what
  makes Meta retry in the first place.

A test delivers 8 messages with random retries and shuffling, 200 times, and checks that
each is processed exactly once and in timestamp order. Another test sends a full project
through the real webhook endpoint in shuffled, retried batches.

## Results

`scripts/evaluate.py` generates 24 projects (167 scanned pages: POs, challans and bills,
slightly rotated and blurred), injects known problems into some bills, and leaves 6
projects clean to measure false alarms.

| Metric | Result |
|---|---|
| Fields extracted correctly | **2,202 / 2,209 (99.7%)**: doc numbers, dates, PO refs, challan lists, totals, item codes, quantities, rates, amounts |
| Injected problems caught | **32 / 32 (100%)** across all 7 types |
| False alarms | 3 (2 over-billing, 1 total), caused by single-digit OCR misreads on a challan |
| Clean projects with any alarm | **0 / 6** |
| Time per page | ~2 s on a laptop CPU, no LLM calls |

The documents are synthetic (rendered by `sitecheck/synth.py`), so these numbers show
the pipeline works on clean, consistently laid-out scans. Real site photos are harder.
That is where an LLM with structured output, checked against the same rules, would be
added as a fallback for pages the rule-based reader is unsure about.

## Run it

```bash
pip install -r requirements.txt
python -m pytest -q                         # 19 tests (includes OCR end to end)
python scripts/evaluate.py --n 24           # the table above (~6 minutes on CPU)
uvicorn sitecheck.api:app --port 8000       # needs WHATSAPP_APP_SECRET, WHATSAPP_VERIFY_TOKEN, WHATSAPP_TOKEN
```

| Endpoint | Purpose |
|---|---|
| `GET /webhook/whatsapp` | Meta verification handshake |
| `POST /webhook/whatsapp` | signed message deliveries |
| `POST /upload` | same pipeline for emailed or uploaded files |
| `GET /po/{po_no}/report` | findings, evidence, amount at risk |
| `GET /inbox` | duplicates ignored, late, failed |

## Layout

```
sitecheck/intake.py     webhook signature, inbox with dedupe, ordering, retries
sitecheck/ocr.py        OCR, row reconstruction, second read of uncertain cells
sitecheck/extract.py    document type, header fields, table lines, each with evidence
sitecheck/verify.py     the seven checks, money at risk, confirmed vs check_reading
sitecheck/pipeline.py   ledger per PO; verification recomputed on every new document
sitecheck/api.py        FastAPI service, Graph API media download
sitecheck/synth.py      synthetic POs, challans and bills with known problems
scripts/evaluate.py     extraction and detection scoring
tests/                  19 tests
```

## License

MIT
