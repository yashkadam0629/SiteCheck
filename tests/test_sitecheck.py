import hashlib
import hmac
import json
import random

import pytest
from fastapi.testclient import TestClient

from sitecheck.api import LocalMediaStore, create_app
from sitecheck.extract import fix_code, norm_ref, num
from sitecheck.intake import Inbox, parse_messages, verify_signature
from sitecheck.pipeline import Ledger
from sitecheck.synth import ITEMS, build


# ---------------- parsing helpers ----------------

@pytest.mark.parametrize("raw,val", [("1,23,456.50", 123456.5), ("6O,782.00", 60782.0), ("1.234.56", 1234.56),
                                     ("826", 826.0)])
def test_num(raw, val):
    assert num(raw) == val


def test_num_rejects_text():
    with pytest.raises(ValueError):
        num("abc")


@pytest.mark.parametrize("raw,ref", [("P0/26/773", "PO/26/773"), ("0C-2369", "DC-2369"), ("RA-O2", "RA-02"),
                                     ("DC-23O9", "DC-2309")])
def test_norm_ref(raw, ref):
    assert norm_ref(raw) == ref


def test_fix_code_snaps_to_item_master():
    assert fix_code("CEM-0PC53", list(ITEMS)) == "CEM-OPC53"
    assert fix_code("XYZ-12345", list(ITEMS)) == "XYZ-12345"   # unknown stays unknown


# ---------------- end to end on rendered scans ----------------

@pytest.fixture(scope="module")
def project(tmp_path_factory):
    d = tmp_path_factory.mktemp("p")
    truth = build(d, seed=12)          # carries a rate mismatch and a duplicate challan
    ledger = Ledger()
    for f in truth["files"]:
        ledger.add_image(d / f, name=f)
    return d, truth, ledger


def test_extraction_matches_truth(project):
    _, truth, ledger = project
    po_no = truth["po"]["no"]
    po = ledger.pos[po_no]
    assert {ln.code.value: ln.rate.value for ln in po.lines} == {x["code"]: x["rate"] for x in truth["po"]["lines"]}
    assert sorted(ledger.challans[po_no]) == sorted(c["no"] for c in truth["challans"])
    for b in truth["bills"]:
        got = ledger.bills[po_no][b["no"]]
        assert got.total.value == pytest.approx(b["total"])
        assert [c.value for c in got.challans] == b["challans"]


def test_findings_match_injected_issues(project):
    _, truth, ledger = project
    fs = ledger.findings(truth["po"]["no"])
    assert {(f.bill, f.type, f.code) for f in fs} == {(i["bill"], i["type"], i["code"]) for i in truth["issues"]}


def test_every_finding_points_at_evidence(project):
    _, truth, ledger = project
    for f in ledger.findings(truth["po"]["no"]):
        assert f.evidence and all(len(e["bbox"]) == 4 and e["file"] for e in f.evidence)


# ---------------- webhook intake ----------------

def wa_payload(msgs):
    return {"object": "whatsapp_business_account", "entry": [{"id": "1", "changes": [{"field": "messages", "value": {
        "messaging_product": "whatsapp", "messages": msgs}}]}]}


def wa_msg(i, ts, sender="919800000001", media="m1"):
    return {"from": sender, "id": f"wamid.{i}", "timestamp": str(ts), "type": "image",
            "image": {"id": media, "mime_type": "image/jpeg"}}


def test_signature():
    body = b'{"a":1}'
    sig = "sha256=" + hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
    assert verify_signature("s3cret", body, sig)
    assert not verify_signature("s3cret", body + b" ", sig)
    assert not verify_signature("s3cret", body, None)


def test_parse_messages():
    m = parse_messages(wa_payload([wa_msg(1, 100)]))[0]
    assert (m["id"], m["ts"], m["media_id"]) == ("wamid.1", 100, "m1")


def test_duplicates_processed_once_and_in_order():
    rng = random.Random(0)
    for trial in range(200):
        clock = [1000.0]
        inbox = Inbox(hold_seconds=5, clock=lambda: clock[0])
        msgs = [{"id": f"w{trial}-{i}", "from": "s", "ts": 100 + i, "type": "image", "media_id": str(i)}
                for i in range(8)]
        deliveries = msgs + [rng.choice(msgs) for _ in range(rng.randint(1, 8))]   # retries
        rng.shuffle(deliveries)
        for m in deliveries:
            inbox.receive(m)
            clock[0] += rng.uniform(0, 1)
        seen = []
        clock[0] += 10
        inbox.drain(lambda m: seen.append(m["ts"]))
        assert seen == sorted(seen) and len(seen) == len(set(seen)) == 8


def test_late_message_is_processed_and_marked():
    clock = [0.0]
    inbox = Inbox(hold_seconds=2, clock=lambda: clock[0])
    seen = []
    inbox.receive({"id": "b", "from": "s", "ts": 20, "type": "text"})
    clock[0] = 5
    inbox.drain(lambda m: seen.append(m["id"]))
    inbox.receive({"id": "a", "from": "s", "ts": 10, "type": "text"})   # older, but arrives after b was done
    clock[0] = 10
    inbox.drain(lambda m: seen.append(m["id"]))
    assert seen == ["b", "a"] and inbox.stats()["late"] == 1


def test_failed_processing_is_retried_then_parked():
    inbox = Inbox(hold_seconds=0)
    inbox.receive({"id": "x", "from": "s", "ts": 1, "type": "text"})
    def boom(m):
        raise RuntimeError("media download failed")
    for _ in range(3):
        inbox.drain(boom)
    assert inbox.stats().get("failed") == 1


def test_webhook_end_to_end(project):
    d, truth, _ = project
    mapping = {f"media-{i}": str(d / f) for i, f in enumerate(truth["files"])}
    app = create_app(media=LocalMediaStore(mapping), app_secret="s3cret", verify_token="tok")
    c = TestClient(app)
    assert c.get("/webhook/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "tok",
                                               "hub.challenge": "42"}).text == "42"
    msgs = [wa_msg(i, 1000 + i, media=f"media-{i}") for i in range(len(truth["files"]))]
    rng = random.Random(1)
    batches = [msgs[i:i + 3] for i in range(0, len(msgs), 3)]
    batches.append([msgs[0], msgs[-1]])        # Meta retry of two messages
    rng.shuffle(batches)
    for b in batches:
        body = json.dumps(wa_payload(b)).encode()
        sig = "sha256=" + hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
        assert c.post("/webhook/whatsapp", content=body, headers={"X-Hub-Signature-256": sig}).status_code == 200
    assert c.post("/webhook/whatsapp", content=b"{}", headers={"X-Hub-Signature-256": "sha256=bad"}).status_code == 401
    stats = c.get("/inbox").json()
    assert stats["done"] == len(truth["files"]) and stats["duplicates_ignored"] == 2
    rep = c.get(f"/po/{truth['po']['no']}/report").json()
    assert {(f["bill"], f["type"]) for f in rep["findings"]} == {(i["bill"], i["type"]) for i in truth["issues"]}
    assert rep["amount_at_risk"] > 0
