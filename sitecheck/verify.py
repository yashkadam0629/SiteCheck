"""Check every billed number against its evidence.

For each RA bill of a purchase order:
  - each cited challan must exist, belong to this PO and not have been billed before
  - each item must be on the PO, at no more than the PO rate
  - billed quantity per item cannot exceed what the cited challans delivered
  - qty x rate must equal the line amount, and the lines must add up to the bill total

A finding names the claim, the evidence it was checked against (file, row, pixel box) and
an estimate of the money at risk, so a reviewer can verify it in seconds."""
from __future__ import annotations

from dataclasses import dataclass, field

from .extract import Doc
from .ocr import LOW_CONF


@dataclass
class Finding:
    bill: str
    type: str
    code: str | None
    message: str
    amount_at_risk: float
    evidence: list = field(default_factory=list)
    status: str = "confirmed"   # confirmed | check_reading (a number it rests on was read with low confidence)


def _tol_amount(x):
    return max(1.0, abs(x) * 0.0005)


def verify_po(po: Doc, challans: dict[str, Doc], bills: list[Doc]) -> list[Finding]:
    out: list[Finding] = []
    po_lines = {ln.code.value: ln for ln in po.lines}
    claimed: dict[str, str] = {}  # challan -> first bill that claimed it
    for bill in sorted(bills, key=lambda b: str(b.no.value if b.no else "")):
        b = str(bill.no.value) if bill.no else bill.file
        if bill.po and po.no and bill.po.value != po.no.value:
            out.append(Finding(b, "wrong_po", None, f"bill refers to {bill.po.value}, not {po.no.value}", 0.0,
                               [bill.po.ev(bill.file), po.no.ev(po.file)]))
            continue
        delivered: dict[str, float] = {}
        delivered_ev: dict[str, list] = {}
        for c in bill.challans:
            ch = challans.get(c.value)
            if ch is None:
                out.append(Finding(b, "unknown_challan", c.value, f"{c.value} is not among the challans received "
                                   f"for {po.no.value if po.no else 'this PO'}", 0.0, [c.ev(bill.file)]))
                continue
            if c.value in claimed:
                risk = sum(ln.qty.value * po_lines[ln.code.value].rate.value for ln in ch.lines
                           if ln.code.value in po_lines and po_lines[ln.code.value].rate)
                out.append(Finding(b, "duplicate_challan", c.value,
                                   f"{c.value} was already billed in {claimed[c.value]}", round(risk, 2),
                                   [c.ev(bill.file), ch.no.ev(ch.file)]))
                continue
            claimed[c.value] = b
            for ln in ch.lines:
                delivered[ln.code.value] = delivered.get(ln.code.value, 0) + ln.qty.value
                delivered_ev.setdefault(ln.code.value, []).append(ln.qty.ev(ch.file))
        line_sum = 0.0
        for ln in bill.lines:
            code = ln.code.value
            amt = ln.amount.value if ln.amount else 0.0
            line_sum += amt
            pl = po_lines.get(code)
            if pl is None:
                out.append(Finding(b, "not_in_po", code, f"{code} is not on the purchase order", round(amt, 2),
                                   [ln.code.ev(bill.file)]))
                continue
            if ln.rate and pl.rate and ln.rate.value > pl.rate.value + 0.005:
                risk = (ln.rate.value - pl.rate.value) * ln.qty.value
                out.append(Finding(b, "rate_mismatch", code,
                                   f"billed at {ln.rate.value:,.2f}, PO rate is {pl.rate.value:,.2f}", round(risk, 2),
                                   [ln.rate.ev(bill.file), pl.rate.ev(po.file)]))
            got = delivered.get(code, 0.0)
            if ln.qty.value > got * 1.005 + 1e-9:
                rate = pl.rate.value if pl.rate else 0
                out.append(Finding(b, "over_billed", code,
                                   f"billed {ln.qty.value:g}, cited challans delivered {got:g}",
                                   round((ln.qty.value - got) * rate, 2),
                                   [ln.qty.ev(bill.file), *delivered_ev.get(code, [])]))
            if ln.rate and ln.amount:
                expect = ln.qty.value * ln.rate.value
                if abs(expect - amt) > _tol_amount(expect):
                    out.append(Finding(b, "arithmetic", code,
                                       f"{ln.qty.value:g} x {ln.rate.value:,.2f} = {expect:,.2f}, billed {amt:,.2f}",
                                       round(amt - expect, 2),
                                       [ln.qty.ev(bill.file), ln.rate.ev(bill.file), ln.amount.ev(bill.file)]))
        if bill.total is not None and abs(bill.total.value - line_sum) > _tol_amount(line_sum):
            out.append(Finding(b, "total_mismatch", None,
                               f"lines add up to {line_sum:,.2f}, bill total says {bill.total.value:,.2f}",
                               round(bill.total.value - line_sum, 2), [bill.total.ev(bill.file)]))
    for f in out:
        if any(e.get("confidence", 1.0) < LOW_CONF for e in f.evidence):
            f.status = "check_reading"
    return out

