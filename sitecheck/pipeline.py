"""Document store per purchase order, with verification recomputed on every new document."""
from __future__ import annotations

import time
from dataclasses import asdict

from .extract import Doc, extract
from .ocr import read, reread
from .synth import ITEMS
from .verify import Finding, verify_po


class Ledger:
    def __init__(self, item_master=None):
        self.item_master = list(item_master or ITEMS)
        self.pos: dict[str, Doc] = {}
        self.challans: dict[str, dict[str, Doc]] = {}
        self.bills: dict[str, dict[str, Doc]] = {}
        self.unmatched: list[Doc] = []
        self.timings: list[float] = []

    def add_image(self, path, name=None) -> Doc:
        t0 = time.perf_counter()
        doc = extract(name or str(path), read(path), self.item_master,
                      reread=lambda bbox: reread(path, bbox))
        self.timings.append(time.perf_counter() - t0)
        self.add(doc)
        return doc

    def add(self, doc: Doc):
        if doc.type == "PO" and doc.no:
            self.pos[doc.no.value] = doc
        elif doc.type == "DC" and doc.po and doc.no:
            self.challans.setdefault(doc.po.value, {})[doc.no.value] = doc   # same number twice: replace
        elif doc.type == "BILL" and doc.po and doc.no:
            self.bills.setdefault(doc.po.value, {})[doc.no.value] = doc
        else:
            self.unmatched.append(doc)

    def findings(self, po_no: str) -> list[Finding]:
        po = self.pos.get(po_no)
        if po is None:
            return []
        return verify_po(po, self.challans.get(po_no, {}), list(self.bills.get(po_no, {}).values()))

    def report(self, po_no: str) -> dict:
        fs = self.findings(po_no)
        return {"po": po_no, "challans": sorted(self.challans.get(po_no, {})),
                "bills": sorted(self.bills.get(po_no, {})),
                "findings": [asdict(f) for f in fs],
                "amount_at_risk": round(sum(max(0.0, f.amount_at_risk) for f in fs), 2)}
