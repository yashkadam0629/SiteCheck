"""HTTP service: WhatsApp webhook in, findings out.

  GET  /webhook/whatsapp          Meta verification handshake (hub.challenge)
  POST /webhook/whatsapp          signed message deliveries (X-Hub-Signature-256)
  POST /upload                    the same pipeline for files sent by email or uploaded
  GET  /po/{po_no}/report         findings with evidence and amount at risk
  GET  /inbox                     intake counters (duplicates ignored, late, failed)
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

import httpx
from fastapi import FastAPI, File, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import PlainTextResponse

from .intake import Inbox, parse_messages, verify_signature
from .pipeline import Ledger


class GraphMediaStore:
    """Downloads WhatsApp media through the Graph API (needs WHATSAPP_TOKEN)."""

    def __init__(self, token: str, version: str = "v21.0"):
        self.h = {"Authorization": f"Bearer {token}"}
        self.base = f"https://graph.facebook.com/{version}"

    def fetch(self, media_id: str) -> Path:
        meta = httpx.get(f"{self.base}/{media_id}", headers=self.h, timeout=20).json()
        data = httpx.get(meta["url"], headers=self.h, timeout=60).content
        f = Path(tempfile.mkdtemp()) / f"{media_id}.{meta.get('mime_type', 'image/jpeg').split('/')[-1]}"
        f.write_bytes(data)
        return f


class LocalMediaStore:
    """For tests and demos: media ids map to files on disk."""

    def __init__(self, mapping: dict[str, str]):
        self.mapping = mapping

    def fetch(self, media_id: str) -> Path:
        return Path(self.mapping[media_id])


def create_app(media=None, app_secret: str | None = None, verify_token: str | None = None,
               ledger: Ledger | None = None, inbox: Inbox | None = None) -> FastAPI:
    app = FastAPI(title="SiteCheck", version="0.1.0")
    app_secret = app_secret or os.environ.get("WHATSAPP_APP_SECRET", "")
    verify_token = verify_token or os.environ.get("WHATSAPP_VERIFY_TOKEN", "")
    media = media or GraphMediaStore(os.environ.get("WHATSAPP_TOKEN", ""))
    ledger = ledger or Ledger()
    inbox = inbox or Inbox(hold_seconds=0)
    app.state.ledger, app.state.inbox = ledger, inbox

    def process(msg: dict):
        if msg["type"] in ("image", "document") and msg.get("media_id"):
            ledger.add_image(media.fetch(msg["media_id"]), name=msg.get("filename") or msg["media_id"])

    @app.get("/webhook/whatsapp", response_class=PlainTextResponse)
    def handshake(mode: str = Query(alias="hub.mode"), token: str = Query(alias="hub.verify_token"),
                  challenge: str = Query(alias="hub.challenge")):
        if mode == "subscribe" and verify_token and token == verify_token:
            return challenge
        raise HTTPException(403, "verification failed")

    @app.post("/webhook/whatsapp")
    async def webhook(request: Request, x_hub_signature_256: str | None = Header(None)):
        body = await request.body()
        if not verify_signature(app_secret, body, x_hub_signature_256):
            raise HTTPException(401, "bad signature")
        new = [m["id"] for m in parse_messages(json.loads(body)) if inbox.receive(m)]
        processed = inbox.drain(process)
        # always 200 quickly: Meta retries anything else, which is exactly the duplicate problem
        return {"accepted": new, "processed": processed}

    @app.post("/upload")
    async def upload(file: UploadFile = File(...)):
        f = Path(tempfile.mkdtemp()) / (file.filename or "upload.jpg")
        f.write_bytes(await file.read())
        doc = ledger.add_image(f, name=file.filename)
        return {"type": doc.type, "no": doc.no.value if doc.no else None, "warnings": doc.warnings}

    @app.get("/po/{po_no:path}/report")
    def report(po_no: str):
        if po_no not in ledger.pos:
            raise HTTPException(404, "unknown PO")
        return ledger.report(po_no)

    @app.get("/inbox")
    def inbox_stats():
        return inbox.stats()

    return app
