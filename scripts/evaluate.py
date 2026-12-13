"""Score SiteCheck on generated projects with known truth.

Extraction: every header field and every line value compared with what was rendered.
Verification: findings compared with the injected problems (precision / recall per type),
plus false alarms on projects with no problems. Latency is OCR + extraction per page on CPU."""
import argparse
import json
import statistics
import sys
import tempfile
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sitecheck.pipeline import Ledger  # noqa: E402
from sitecheck.synth import build  # noqa: E402


def d2(iso):
    y, m, d = iso.split("-")
    return f"{d}-{m}-{y}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=24)
    ap.add_argument("--start", type=int, default=100)
    a = ap.parse_args()
    fields = Counter()
    fields_ok = Counter()
    tp, fp, fn = Counter(), Counter(), Counter()
    clean_projects = clean_with_alarm = 0
    risk_found = 0.0
    review = Counter()
    timings = []
    with tempfile.TemporaryDirectory() as tmp:
        for s in range(a.start, a.start + a.n):
            d = Path(tmp) / str(s)
            t = build(d, seed=s)
            led = Ledger()
            for f in t["files"]:
                led.add_image(d / f, name=f)
            timings += led.timings
            po_no = t["po"]["no"]

            def chk(name, got, want):
                fields[name] += 1
                fields_ok[name] += int(got == want)

            po = led.pos.get(po_no)
            chk("doc number", po.no.value if po else None, po_no)
            for want in [t["po"], *t["challans"], *t["bills"]]:
                if want["type"] == "PO":
                    got = po
                elif want["type"] == "DC":
                    got = led.challans.get(po_no, {}).get(want["no"])
                else:
                    got = led.bills.get(po_no, {}).get(want["no"])
                if want["type"] != "PO":
                    chk("doc number", got.no.value if got else None, want["no"])
                    chk("PO reference", got.po.value if got and got.po else None, po_no)
                chk("date", got.date.value if got and got.date else None, d2(want["date"]))
                if "total" in want:
                    chk("total", round(got.total.value, 2) if got and got.total else None, want["total"])
                if want["type"] == "BILL":
                    chk("challans cited", [c.value for c in got.challans] if got else None, want["challans"])
                gl = {ln.code.value: ln for ln in (got.lines if got else [])}
                for wl in want["lines"]:
                    g = gl.get(wl["code"])
                    chk("item code", bool(g), True)
                    chk("quantity", g.qty.value if g else None, float(wl["qty"]))
                    if "rate" in wl:
                        chk("rate", g.rate.value if g and g.rate else None, float(wl["rate"]))
                        chk("amount", round(g.amount.value, 2) if g and g.amount else None, wl["amount"])
            fl = led.findings(po_no)
            found = {(f.bill, f.type, f.code) for f in fl if f.status == "confirmed"}
            flagged = {(f.bill, f.type, f.code) for f in fl if f.status != "confirmed"}
            truth = {(i["bill"], i["type"], i["code"]) for i in t["issues"]}
            for x in found & truth:
                tp[x[1]] += 1
            for x in found - truth:
                fp[x[1]] += 1
            for x in truth - found:
                fn[x[1]] += 1
                review["missed_but_flagged_for_review"] += int(x in flagged)
            review["check_reading_flags"] += len(flagged)
            review["check_reading_flags_that_were_real"] += len(flagged & truth)
            if not truth:
                clean_projects += 1
                clean_with_alarm += int(bool(found))
            risk_found += led.report(po_no)["amount_at_risk"]
            print(f"seed {s}: {len(t['files'])} docs, injected {sorted(x[1] for x in truth)}, "
                  f"found {sorted(x[1] for x in found)}, check-reading {sorted(x[1] for x in flagged)}", flush=True)
    types = sorted(set(tp) | set(fp) | set(fn))
    T, P, N = sum(tp.values()), sum(fp.values()), sum(fn.values())
    out = {
        "projects": a.n, "pages": len(timings),
        "extraction_accuracy": {k: round(fields_ok[k] / fields[k], 4) for k in sorted(fields)},
        "extraction_fields_total": sum(fields.values()),
        "extraction_fields_correct": sum(fields_ok.values()),
        "detection": {"precision": round(T / (T + P), 4) if T + P else None,
                      "recall": round(T / (T + N), 4) if T + N else None,
                      "true_positives": T, "false_positives": P, "missed": N},
        "by_type": {k: {"found": tp[k], "false_alarm": fp[k], "missed": fn[k]} for k in types},
        "clean_projects": clean_projects, "clean_projects_with_any_alarm": clean_with_alarm,
        "needs_human_check": dict(review),
        "seconds_per_page_median": round(statistics.median(timings), 2),
        "amount_at_risk_flagged_inr": round(risk_found, 2),
        "llm_calls": 0,
    }
    Path("reports").mkdir(exist_ok=True)
    Path("reports/metrics.json").write_text(json.dumps(out, indent=2))
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
