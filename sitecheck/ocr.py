"""CPU OCR (RapidOCR / PaddleOCR models in ONNX) and reconstruction of reading-order rows."""
from __future__ import annotations

import math
from dataclasses import dataclass
from functools import lru_cache

DET = {"box_thresh": 0.3, "text_score": 0.3, "unclip_ratio": 2.0}


@dataclass
class Word:
    text: str
    conf: float
    x0: float
    y0: float
    x1: float
    y1: float

    @property
    def yc(self):
        return (self.y0 + self.y1) / 2

    @property
    def h(self):
        return self.y1 - self.y0

    def bbox(self):
        return [round(self.x0), round(self.y0), round(self.x1), round(self.y1)]


@lru_cache(maxsize=1)
def _engine():
    from rapidocr_onnxruntime import RapidOCR
    return RapidOCR()


def read(image_path) -> list[list[Word]]:
    import numpy as np
    from PIL import Image
    arr = np.asarray(Image.open(image_path).convert("RGB"))
    result, _ = _engine()(arr, **DET)
    words, angles = [], []
    for box, text, conf in result or []:
        if not text.strip():
            continue
        xs, ys = [p[0] for p in box], [p[1] for p in box]
        words.append(Word(text.strip(), float(conf), min(xs), min(ys), max(xs), max(ys)))
        if box[1][0] - box[0][0] > 80:
            angles.append(math.degrees(math.atan2(box[1][1] - box[0][1], box[1][0] - box[0][0])))
    angles.sort()
    t = math.tan(math.radians(angles[len(angles) // 2])) if angles else 0.0
    key = {id(w): w.yc - ((w.x0 + w.x1) / 2) * t for w in words}
    rows: list[list[Word]] = []
    for w in sorted(words, key=lambda w: key[id(w)]):
        for r in rows:
            ref = sum(key[id(x)] for x in r) / len(r)
            if abs(key[id(w)] - ref) < 0.55 * max(w.h, r[0].h):
                r.append(w)
                break
        else:
            rows.append([w])
    rows = [sorted(r, key=lambda w: w.x0) for r in rows]
    return sorted(rows, key=lambda r: sum(key[id(w)] for w in r) / len(r))


LOW_CONF = 0.6


def reread(image_path, bbox, pad: int = 10, scale: int = 3):
    """Second look at one low-confidence cell: crop it, upscale, pad onto a white canvas and
    run detection + recognition again. Returns (text, confidence) or None."""
    import numpy as np
    from PIL import Image
    im = Image.open(image_path).convert("RGB")
    x0, y0, x1, y1 = bbox
    c = im.crop((max(0, x0 - pad), max(0, y0 - pad), x1 + pad, y1 + pad))
    c = c.resize((c.width * scale, c.height * scale), Image.LANCZOS)
    canvas = Image.new("RGB", (c.width + 80, c.height + 80), "white")
    canvas.paste(c, (40, 40))
    result, _ = _engine()(np.asarray(canvas), **DET)
    if not result:
        return None
    result.sort(key=lambda r: min(p[0] for p in r[0]))
    text = "".join(r[1] for r in result)
    conf = min(float(r[2]) for r in result)
    return text, conf
