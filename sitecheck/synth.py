"""Synthetic construction paperwork for one purchase order: the PO, delivery challans
and contractor RA (running account) bills, rendered as slightly skewed, noisy scans.

Bills can carry injected problems with known ground truth, so the checker can be
scored for both catching problems and not raising false alarms. All names are invented."""
from __future__ import annotations

import json
import zlib
import random
from datetime import date, timedelta
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

ITEMS = {  # item master: code -> (description, unit, rate range)
    "CEM-OPC53": ("OPC 53 Grade Cement", "bag", (380, 420)),
    "TMT-FE500": ("TMT Bar Fe500D 12mm", "MT", (58000, 64000)),
    "AGG-20MM": ("20mm Aggregate", "cum", (1400, 1700)),
    "SND-MSAND": ("Manufactured Sand", "cum", (1500, 1900)),
    "BLK-AAC150": ("AAC Block 600x200x150", "nos", (55, 70)),
    "RMC-M25": ("Ready Mix Concrete M25", "cum", (5200, 5800)),
    "WPF-CHEM": ("Waterproofing Compound", "kg", (140, 180)),
    "PLY-18MM": ("Shuttering Plywood 18mm", "sheet", (1900, 2300)),
}
INTEGER_UNITS = {"bag", "nos", "sheet", "kg"}
VENDORS = ["Shreeji Build Supplies", "Konkan Infra Materials", "Sahyadri Traders", "Mulund Steel Depot"]
PROJECTS = ["Tower B, Bhandup West", "Wing C, Thane (W)", "Plot 14, Airoli", "Phase 2, Kanjurmarg"]
# total_mismatch is injected separately (inject_total_mismatch) after the bill totals are final
ISSUE_TYPES = ["over_billed", "rate_mismatch", "arithmetic", "not_in_po", "unknown_challan", "duplicate_challan"]

FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
FONT_B = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


def _q(unit, x):
    return int(round(x)) if unit in INTEGER_UNITS else round(x, 2)


def make_project(seed: int) -> dict:
    rng = random.Random(seed)
    vendor, site = rng.choice(VENDORS), rng.choice(PROJECTS)
    po_no = f"PO/26/{rng.randint(100, 999)}"
    d0 = date(2026, 6, 1) + timedelta(days=rng.randrange(120))
    codes = rng.sample(list(ITEMS), rng.randint(3, 5))
    po_lines = []
    for c in codes:
        desc, unit, (lo, hi) = ITEMS[c]
        qty = _q(unit, {"bag": rng.randint(400, 2000), "MT": rng.uniform(8, 40), "nos": rng.randint(2000, 9000),
                        "kg": rng.randint(200, 900), "sheet": rng.randint(60, 300)}.get(unit, rng.uniform(40, 220)))
        rate = rng.randrange(lo, hi + 1)
        po_lines.append({"code": c, "desc": desc, "unit": unit, "qty": qty, "rate": rate,
                         "amount": round(qty * rate, 2)})
    po = {"type": "PO", "no": po_no, "date": d0.isoformat(), "vendor": vendor, "site": site,
          "lines": po_lines, "total": round(sum(x["amount"] for x in po_lines), 2)}

    # deliveries: 3-5 challans, each delivering part of some PO lines
    challans = []
    delivered = {x["code"]: 0 for x in po_lines}
    for k in range(rng.randint(3, 5)):
        lines = []
        for pl in rng.sample(po_lines, rng.randint(1, len(po_lines))):
            left = pl["qty"] - delivered[pl["code"]]
            if left <= 0:
                continue
            q = _q(pl["unit"], min(left, pl["qty"] * rng.uniform(0.15, 0.4)))
            if q <= 0:
                continue
            delivered[pl["code"]] += q
            lines.append({"code": pl["code"], "desc": pl["desc"], "unit": pl["unit"], "qty": q})
        if lines:
            challans.append({"type": "DC", "no": f"DC-{rng.randint(1000, 9999)}", "po": po_no, "vendor": vendor,
                             "date": (d0 + timedelta(days=5 + 6 * k)).isoformat(), "lines": lines})

    # bills: RA-01 covers the first challans, RA-02 the rest
    split = max(1, len(challans) // 2)
    groups = [challans[:split], challans[split:]] if len(challans) > 1 else [challans]
    bills, issues = [], []
    n_issues = rng.choice([0, 0, 1, 1, 2, 3])
    planned = rng.sample(ISSUE_TYPES, n_issues)
    for b_i, grp in enumerate(groups):
        if not grp:
            continue
        qty = {}
        for ch in grp:
            for ln in ch["lines"]:
                qty[ln["code"]] = qty.get(ln["code"], 0) + ln["qty"]
        rate = {pl["code"]: pl["rate"] for pl in po_lines}
        lines = [{"code": c, "desc": ITEMS[c][0], "unit": ITEMS[c][1], "qty": _q(ITEMS[c][1], q), "rate": rate[c],
                  "amount": round(_q(ITEMS[c][1], q) * rate[c], 2)} for c, q in qty.items()]
        cited = [ch["no"] for ch in grp]
        bill = {"type": "BILL", "no": f"RA-0{b_i + 1}", "po": po_no, "vendor": vendor,
                "date": (d0 + timedelta(days=40 + 30 * b_i)).isoformat(), "challans": cited, "lines": lines}
        last = b_i == len(groups) - 1
        for it in list(planned):
            # each issue goes into the last bill, except duplicate_challan which needs two bills
            if not last:
                continue
            ln = rng.choice(bill["lines"])
            if it == "over_billed":
                ln["qty"] = _q(ln["unit"], ln["qty"] * rng.uniform(1.15, 1.4) + 1)
                ln["amount"] = round(ln["qty"] * ln["rate"], 2)
                issues.append({"bill": bill["no"], "type": it, "code": ln["code"]})
            elif it == "rate_mismatch":
                ln["rate"] = int(ln["rate"] * rng.uniform(1.04, 1.12)) + 1
                ln["amount"] = round(ln["qty"] * ln["rate"], 2)
                issues.append({"bill": bill["no"], "type": it, "code": ln["code"]})
            elif it == "arithmetic":
                ln["amount"] = round(ln["amount"] + rng.choice([1, -1]) * rng.randint(500, 9000), 2)
                issues.append({"bill": bill["no"], "type": it, "code": ln["code"]})
            elif it == "not_in_po":
                c = rng.choice([c for c in ITEMS if c not in codes])
                desc, unit, (lo, hi) = ITEMS[c]
                q = _q(unit, rng.uniform(10, 60))
                r = rng.randrange(lo, hi + 1)
                bill["lines"].append({"code": c, "desc": desc, "unit": unit, "qty": q, "rate": r,
                                      "amount": round(q * r, 2)})
                issues.append({"bill": bill["no"], "type": it, "code": c})
            elif it == "unknown_challan":
                fake = f"DC-{rng.randint(1000, 9999)}"
                bill["challans"].append(fake)
                issues.append({"bill": bill["no"], "type": it, "code": fake})
            elif it == "duplicate_challan" and len(bills) >= 1:
                dup = bills[0]["challans"][0]
                bill["challans"].append(dup)
                issues.append({"bill": bill["no"], "type": it, "code": dup})
            planned.remove(it)
        bill["total"] = round(sum(x["amount"] for x in bill["lines"]), 2)
        bills.append(bill)
    return {"seed": seed, "po": po, "challans": challans, "bills": bills, "issues": issues}


def inject_total_mismatch(project: dict, rng: random.Random):
    b = project["bills"][-1]
    b["total"] = round(b["total"] + rng.choice([1, -1]) * rng.randint(1000, 25000), 2)
    project["issues"].append({"bill": b["no"], "type": "total_mismatch", "code": None})


# ---------------- rendering ----------------

def _money(x):
    return f"{x:,.2f}"


def _qty(unit, x):
    return f"{int(x)}" if unit in INTEGER_UNITS else f"{x:.2f}"


def render(doc: dict, path, seed: int = 0, noise: bool = True):
    rng = random.Random(seed)
    W, H = 1240, 1754
    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)
    f, fb, ft = ImageFont.truetype(FONT, 22), ImageFont.truetype(FONT_B, 24), ImageFont.truetype(FONT_B, 34)
    y = 70
    title = {"PO": "PURCHASE ORDER", "DC": "DELIVERY CHALLAN", "BILL": "RA BILL (RUNNING ACCOUNT)"}[doc["type"]]
    d.text((80, y), doc["vendor"] if doc["type"] != "PO" else "Kadambari Developers Pvt Ltd", font=fb, fill="black")
    y += 60
    d.text((80, y), title, font=ft, fill="black")
    y += 80
    meta = []
    if doc["type"] == "PO":
        meta = [("PO No", doc["no"]), ("Date", _d(doc["date"])), ("Supplier", doc["vendor"]), ("Site", doc["site"])]
    elif doc["type"] == "DC":
        meta = [("Challan No", doc["no"]), ("Date", _d(doc["date"])), ("PO Ref", doc["po"])]
    else:
        meta = [("Bill No", doc["no"]), ("Date", _d(doc["date"])), ("PO Ref", doc["po"]),
                ("Challans", ", ".join(doc["challans"]))]
    for k, v in meta:
        d.text((80, y), f"{k}: {v}", font=f, fill="black")
        y += 40
    y += 30
    cols = [("Item", 80), ("Description", 280), ("Unit", 640), ("Qty", 740)]
    if doc["type"] != "DC":
        cols += [("Rate", 880), ("Amount", 1030)]
    d.line((70, y - 10, W - 70, y - 10), fill="black", width=2)
    for name, x in cols:
        d.text((x, y), name, font=fb, fill="black")
    y += 44
    d.line((70, y - 8, W - 70, y - 8), fill="black", width=1)
    for ln in doc["lines"]:
        vals = [ln["code"], ln["desc"], ln["unit"], _qty(ln["unit"], ln["qty"])]
        if doc["type"] != "DC":
            vals += [_money(ln["rate"]), _money(ln["amount"])]
        for (name, x), v in zip(cols, vals):
            d.text((x, y), str(v), font=f, fill="black")
        y += 42
    d.line((70, y, W - 70, y), fill="black", width=1)
    if doc["type"] != "DC":
        y += 20
        d.text((800, y), f"Total: {_money(doc['total'])}", font=fb, fill="black")
    y += 120
    d.text((80, y), "Authorised Signatory", font=f, fill="black")
    if noise:
        img = img.rotate(rng.uniform(-1.2, 1.2), expand=False, fillcolor="white", resample=Image.BICUBIC)
        img = img.filter(ImageFilter.GaussianBlur(rng.uniform(0.2, 0.7)))
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    img.save(path, quality=80)
    return path


def _d(iso):
    y, m, dd = iso.split("-")
    return f"{dd}-{m}-{y}"


def build(out_dir, seed: int, total_mismatch_rate: float = 0.15) -> dict:
    """Write one project's documents as images plus truth.json."""
    p = make_project(seed)
    rng = random.Random(seed * 7 + 1)
    if rng.random() < total_mismatch_rate:
        inject_total_mismatch(p, rng)
    out = Path(out_dir)
    files = []
    for doc in [p["po"], *p["challans"], *p["bills"]]:
        name = f"{doc['type']}_{doc['no'].replace('/', '-')}.jpg"
        render(doc, out / name, seed=zlib.crc32(f"{seed}:{name}".encode()))
        files.append(name)
    p["files"] = files
    (out / "truth.json").write_text(json.dumps(p, indent=2))
    return p
