"""Turn OCR rows into a structured document. Every extracted value carries its evidence:
the file, the row and the pixel box it came from, so any number in a finding can be traced
back to the exact spot on the scan."""
from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field

from .ocr import LOW_CONF, Word

REREAD_BELOW = 0.8   # cells under this confidence get a second, upscaled read

ITEM_CODE = re.compile(r"^[A-Z0-9]{2,4}-[A-Z0-9]{3,7}$")


@dataclass
class Value:
    value: object
    text: str
    row: int
    bbox: list
    conf: float = 1.0
    reread: bool = False

    def ev(self, file):
        return {"file": file, "row": self.row, "bbox": self.bbox, "text": self.text,
                "confidence": round(self.conf, 3), "reread": self.reread}


@dataclass
class Line:
    code: Value
    qty: Value
    rate: Value | None = None
    amount: Value | None = None
    unit: str = ""


@dataclass
class Doc:
    file: str
    type: str | None = None
    no: Value | None = None
    date: Value | None = None
    po: Value | None = None
    challans: list[Value] = field(default_factory=list)
    lines: list[Line] = field(default_factory=list)
    total: Value | None = None
    warnings: list[str] = field(default_factory=list)


def num(s: str) -> float:
    s = s.replace("O", "0").replace("o", "0").replace(" ", "")
    s = re.sub(r"[^\d.,-]", "", s)
    if s.count(".") > 1:              # "1.234.56" -> thousands dots misread
        head, _, tail = s.rpartition(".")
        s = head.replace(".", "") + "." + tail
    s = s.replace(",", "")
    if not re.fullmatch(r"-?\d+(\.\d+)?", s):
        raise ValueError(f"not a number: {s!r}")
    return float(s)


def fix_code(raw: str, known: list[str]) -> str:
    c = raw.upper().replace(" ", "").replace("_", "-")
    if c in known:
        return c
    m = difflib.get_close_matches(c, known, n=1, cutoff=0.75)
    return m[0] if m else c


def norm_ref(raw: str) -> str:
    """Document numbers: PO/26/773, DC-2369, RA-02. OCR often swaps O and 0."""
    s = raw.upper().replace(" ", "")
    s = re.sub(r"^P0", "PO", s)
    s = re.sub(r"^0C-", "DC-", s)
    s = re.sub(r"^RA-O", "RA-0", s)
    head, sep, tail = s.partition("/") if "/" in s else s.partition("-")
    return head + sep + tail.replace("O", "0")


def _row_text(r):
    return " ".join(w.text for w in r)


def _span(words: list[Word]):
    return [round(min(w.x0 for w in words)), round(min(w.y0 for w in words)),
            round(max(w.x1 for w in words)), round(max(w.y1 for w in words))]


def extract(file: str, rows: list[list[Word]], item_master: list[str], reread=None) -> Doc:
    """reread: optional callable(bbox) -> (text, conf) for a second look at uncertain cells."""
    doc = Doc(file)
    # OCR often drops spaces ("PURCHASEORDER", "PONo:"), so compare without them
    head = re.sub(r"\s", "", " ".join(_row_text(r) for r in rows[:6]).upper())
    if "RUNNINGACCOUNT" in head or "RABILL" in head or "BILLNO" in head:
        doc.type = "BILL"
    elif "DELIVERYCHALLAN" in head or "CHALLANNO" in head:
        doc.type = "DC"
    elif "PURCHASEORDER" in head or "PONO" in head:
        doc.type = "PO"

    label_re = {
        "no": r"(?:PO\s*No|Challan\s*No|Bill\s*No)\s*[:.]?\s*(\S+)",
        "date": r"Date\s*[:.]?\s*(\d{1,2}[-/.]\d{1,2}[-/.]\d{4})",
        "po": r"PO\s*Ref\s*[:.]?\s*(\S+)",
        "challans": r"Challans\s*[:.]\s*(.+)",
        "total": r"Total\s*[:.]?\s*([\d,.\sO]+)$",
    }
    header_idx = None
    for i, r in enumerate(rows):
        t = _row_text(r)
        for k, pat in label_re.items():
            m = re.search(pat, t, re.I)
            if not m:
                continue
            raw = m.group(1).strip()
            v = Value(raw, raw, i, _span(r), min(w.conf for w in r))
            if k == "challans":
                doc.challans = [Value(norm_ref(c), c, i, _span(r))
                                for c in re.findall(r"[A-Z0]{2}\s*-\s*\w+", raw, re.I)]
            elif k == "total":
                try:
                    v.value = num(raw)
                    doc.total = v
                except ValueError:
                    doc.warnings.append(f"unreadable total {raw!r}")
            elif k in ("no", "po"):
                v.value = norm_ref(raw)
                if getattr(doc, k) is None:
                    setattr(doc, k, v)
            elif k == "date" and doc.date is None:
                doc.date = v
        low = t.lower()
        if header_idx is None and "item" in low and "qty" in low:
            header_idx = i

    if header_idx is None:
        doc.warnings.append("no table header found")
        return doc
    hdr = rows[header_idx]
    cols = {}
    for w in hdr:
        k = w.text.lower().strip(":")
        if k in ("item", "description", "unit", "qty", "rate", "amount"):
            cols[k] = w.x0
    starts = sorted(cols.items(), key=lambda kv: kv[1])

    def col_of(w):
        best = starts[0][0]
        for name, x in starts:
            if w.x0 >= x - 25:
                best = name
        return best

    for i in range(header_idx + 1, len(rows)):
        r = rows[i]
        t = _row_text(r)
        if re.search(r"total|authori", t, re.I):
            break
        cells: dict[str, list[Word]] = {}
        for w in r:
            cells.setdefault(col_of(w), []).append(w)
        if "item" not in cells or "qty" not in cells:
            continue
        code_txt = "".join(w.text for w in cells["item"])
        code = fix_code(code_txt, item_master)
        if not ITEM_CODE.match(code):
            doc.warnings.append(f"row {i}: unreadable item code {code_txt!r}")
            continue

        def val(name):
            ws = cells.get(name)
            if not ws:
                return None
            txt = "".join(w.text for w in ws)
            conf = min(w.conf for w in ws)
            box = _span(ws)
            again = False
            if reread and conf < REREAD_BELOW:
                r = reread(box)
                if r and r[1] > conf:
                    txt, conf, again = r[0], r[1], True
            try:
                return Value(num(txt), txt, i, box, conf, again)
            except ValueError:
                doc.warnings.append(f"row {i}: unreadable {name} {txt!r}")
                return None

        q = val("qty")
        if q is None:
            continue
        unit = " ".join(w.text for w in cells.get("unit", []))
        doc.lines.append(Line(Value(code, code_txt, i, _span(cells["item"])), q, val("rate"), val("amount"), unit))
    return doc
