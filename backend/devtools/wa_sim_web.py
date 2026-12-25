"""The WhatsApp simulator in a browser: a phone-style chat page served by the Graph API stub.

``python -m devtools.wa_sim --web ...`` serves the page at ``/`` on the stub's port. The page
calls a small JSON API under ``/ui/api/``; everything it sends goes to the backend's webhook in
Meta's format, signed like Meta signs it, exactly as the terminal chat does.

Dev tool: anyone who can reach the port can message the bot as any customer. Keep the default
``--host 127.0.0.1`` unless Docker needs ``0.0.0.0``.
"""

from __future__ import annotations

import argparse
import email.parser
import email.policy
import json
import mimetypes
import re
import threading
import time
import urllib.parse
from dataclasses import asdict, dataclass, field
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any

import httpx

from devtools.wa_sim import (
    MetaStub,
    OutboundMessage,
    make_stub_server,
    media_message,
    sign,
    tap_message,
    text_message,
    webhook_payload,
)

PAGE = Path(__file__).with_name("wa_sim_ui.html")
MEDIA_KINDS = {"audio", "image", "document"}


@dataclass
class CustomerMessage:
    """Something the simulated customer sent, and what the backend said to it."""

    phone: str
    kind: str  # text, tap, audio, image, document, resend
    body: str = ""
    media_id: str = ""
    mime_type: str = ""
    filename: str = ""
    status: str = "sending"  # sent, duplicate, ignored, error
    error: str = ""
    at: float = field(default_factory=time.time)


def _digits(phone: str) -> str:
    return re.sub(r"\D", "", phone or "")


def _form(body: bytes, content_type: str) -> tuple[dict[str, str], tuple[bytes, str, str] | None]:
    """Fields and the ``file`` part (data, mime type, filename) of a multipart form."""
    parser = email.parser.BytesParser(policy=email.policy.HTTP)
    message = parser.parsebytes(f"Content-Type: {content_type}\r\n\r\n".encode() + body)
    fields: dict[str, str] = {}
    upload = None
    if not message.is_multipart():
        return fields, upload
    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition")
        data = part.get_payload(decode=True) or b""
        if name == "file":
            upload = (data, part.get_content_type(), part.get_filename() or "file")
        elif name:
            fields[str(name)] = data.decode("utf-8", errors="replace")
    return fields, upload


class WebUI:
    def __init__(
        self,
        *,
        stub: MetaStub,
        api_url: str,
        tenant: str,
        app_secret: str,
        phone_number_id: str,
        default_phone: str = "",
        client: httpx.Client | None = None,
    ) -> None:
        self.stub = stub
        self.api_url = api_url.rstrip("/")
        self.tenant = tenant
        self.webhook_url = f"{self.api_url}/api/v1/webhooks/whatsapp/{tenant}"
        self.app_secret = app_secret
        self.phone_number_id = phone_number_id
        self.default_phone = _digits(default_phone)
        self.client = client or httpx.Client(timeout=30)
        self.sent: list[CustomerMessage] = []
        self.last_body: dict[str, bytes] = {}
        self.cleared_at: dict[str, float] = {}
        self.lock = threading.Lock()

    # ---- sending as the customer ------------------------------------------------------

    def _deliver(self, entry: CustomerMessage, body: bytes) -> CustomerMessage:
        with self.lock:
            self.sent.append(entry)
        try:
            resp = self.client.post(
                self.webhook_url,
                content=body,
                headers={
                    "Content-Type": "application/json",
                    "X-Hub-Signature-256": sign(body, self.app_secret),
                },
            )
        except httpx.HTTPError as exc:
            entry.status, entry.error = "error", f"Backend not reachable at {self.webhook_url}"
            entry.error += f" ({type(exc).__name__})"
            return entry
        if resp.status_code != 200:
            entry.status = "error"
            entry.error = {
                403: "Webhook refused (403): the app secret doesn't match the tenant's.",
                404: f"Webhook refused (404): no active tenant '{self.tenant}'.",
                503: "Webhook refused (503): the tenant has no WhatsApp app secret set.",
            }.get(resp.status_code, f"Webhook refused ({resp.status_code}): {resp.text[:200]}")
            return entry
        ack = resp.json()
        if ack.get("ignored"):
            entry.status = "ignored"
            entry.error = "The backend ignored it: the phone number ID doesn't match the tenant's."
        elif ack.get("duplicates"):
            entry.status = "duplicate"
        else:
            entry.status = "sent"
        return entry

    def _send(self, phone: str, message: dict[str, Any], entry: CustomerMessage) -> CustomerMessage:
        payload = webhook_payload(
            phone_number_id=self.phone_number_id, sender=phone, message=message
        )
        body = json.dumps(payload).encode()
        self.last_body[phone] = body
        return self._deliver(entry, body)

    def send_text(self, phone: str, text: str) -> CustomerMessage:
        phone = _digits(phone)
        return self._send(phone, text_message(text), CustomerMessage(phone, "text", body=text))

    def tap(self, phone: str, wamid: str, index: int) -> CustomerMessage:
        phone = _digits(phone)
        msg = next((m for m in self.stub.messages if m.wamid == wamid and m.to == phone), None)
        if msg is None or not 0 <= index < len(msg.options):
            raise ValueError("That button or row no longer exists.")
        option = msg.options[index]
        entry = CustomerMessage(phone, "tap", body=option.title)
        return self._send(phone, tap_message(option, msg.wamid), entry)

    def send_media(
        self, phone: str, kind: str, data: bytes, mime_type: str, filename: str, caption: str
    ) -> CustomerMessage:
        phone = _digits(phone)
        if kind not in MEDIA_KINDS:
            raise ValueError(f"Unknown attachment kind {kind!r}")
        guessed = mimetypes.guess_type(filename)[0]
        if not mime_type or mime_type == "application/octet-stream":
            mime_type = guessed or "application/octet-stream"
        if kind == "audio" and filename.lower().endswith(".ogg"):
            mime_type = "audio/ogg; codecs=opus"
        media_id = self.stub.add_media(data, mime_type, filename)
        message = media_message(
            kind, media_id, mime_type, caption=caption or None, filename=filename
        )
        entry = CustomerMessage(
            phone,
            kind,
            body=caption,
            media_id=media_id,
            mime_type=mime_type,
            filename=filename,
        )
        return self._send(phone, message, entry)

    def resend(self, phone: str) -> CustomerMessage:
        phone = _digits(phone)
        body = self.last_body.get(phone)
        if body is None:
            raise ValueError("Nothing sent from this number yet.")
        return self._deliver(CustomerMessage(phone, "resend", body="Delivered again"), body)

    def clear(self, phone: str) -> None:
        self.cleared_at[_digits(phone)] = time.time()

    # ---- the conversation -------------------------------------------------------------

    def _bot(self, m: OutboundMessage) -> dict[str, Any]:
        return {
            "from": "bot",
            "id": m.wamid,
            "kind": m.kind,
            "body": m.body,
            "options": [{"title": o.title, "description": o.description} for o in m.options],
            "list_button": m.list_button,
            "filename": m.filename,
            "media_url": f"/_media/{m.media_id}" if m.media_id else "",
            "template": m.template,
            "template_language": m.template_language,
            "template_params": m.template_params,
            "at": m.at,
        }

    def _customer(self, e: CustomerMessage) -> dict[str, Any]:
        item = {"from": "customer", **asdict(e)}
        item["media_url"] = f"/_media/{e.media_id}" if e.media_id else ""
        return item

    def conversation(self, phone: str) -> list[dict[str, Any]]:
        phone = _digits(phone)
        since = self.cleared_at.get(phone, 0.0)
        with self.lock:
            mine = [self._customer(e) for e in self.sent if e.phone == phone and e.at >= since]
        bot = [self._bot(m) for m in list(self.stub.messages) if m.to == phone and m.at >= since]
        return sorted(mine + bot, key=lambda item: item["at"])

    def numbers(self) -> list[str]:
        seen = {e.phone for e in self.sent} | {m.to for m in self.stub.messages}
        if self.default_phone:
            seen.add(self.default_phone)
        return sorted(seen)

    # ---- HTTP -------------------------------------------------------------------------

    def _send_json(self, handler: BaseHTTPRequestHandler, status: int, payload: Any) -> None:
        data = json.dumps(payload).encode()
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)

    def handle_get(self, handler: BaseHTTPRequestHandler, path: str, query: str) -> None:
        params = urllib.parse.parse_qs(query)
        if path == "":
            data = PAGE.read_bytes()
            handler.send_response(200)
            handler.send_header("Content-Type", "text/html; charset=utf-8")
            handler.send_header("Cache-Control", "no-store")
            handler.send_header("Content-Length", str(len(data)))
            handler.end_headers()
            handler.wfile.write(data)
        elif path == "/ui/api/config":
            self._send_json(
                handler,
                200,
                {
                    "tenant": self.tenant,
                    "api": self.api_url,
                    "phone_number_id": self.phone_number_id,
                    "default_phone": self.default_phone,
                    "numbers": self.numbers(),
                },
            )
        elif path == "/ui/api/messages":
            phone = (params.get("phone") or [""])[0]
            self._send_json(handler, 200, {"messages": self.conversation(phone)})
        else:
            self._send_json(handler, 404, {"error": f"unknown path {path}"})

    def handle_post(self, handler: BaseHTTPRequestHandler, path: str) -> None:
        length = int(handler.headers.get("Content-Length") or 0)
        body = handler.rfile.read(length)
        try:
            if path == "/ui/api/media":
                fields, upload = _form(body, handler.headers.get("Content-Type") or "")
                if upload is None:
                    raise ValueError("No file attached.")
                data, mime, filename = upload
                entry = self.send_media(
                    fields.get("phone", ""),
                    fields.get("kind", ""),
                    data,
                    mime,
                    filename,
                    fields.get("caption", ""),
                )
                self._send_json(handler, 200, self._customer(entry))
                return
            args = json.loads(body or b"{}")
            phone = str(args.get("phone") or "")
            if not _digits(phone):
                raise ValueError("Enter the customer's WhatsApp number first.")
            if path == "/ui/api/send":
                text = str(args.get("text") or "").strip()
                if not text:
                    raise ValueError("Type a message first.")
                entry = self.send_text(phone, text)
            elif path == "/ui/api/tap":
                entry = self.tap(phone, str(args.get("id") or ""), int(args.get("index", -1)))
            elif path == "/ui/api/resend":
                entry = self.resend(phone)
            elif path == "/ui/api/clear":
                self.clear(phone)
                self._send_json(handler, 200, {"cleared": True})
                return
            else:
                self._send_json(handler, 404, {"error": f"unknown path {path}"})
                return
            self._send_json(handler, 200, self._customer(entry))
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_json(handler, 400, {"error": str(exc)})


def serve_web(args: argparse.Namespace) -> None:
    """Run the stub and the chat page until Ctrl+C (called by ``wa_sim --web``)."""
    stub = MetaStub(
        media_dir=args.media_dir,
        public_url=args.public_url or f"http://{args.host}:{args.port}",
    )
    web = WebUI(
        stub=stub,
        api_url=args.api,
        tenant=args.tenant,
        app_secret=args.app_secret,
        phone_number_id=args.phone_number_id,
        default_phone=args.phone or "",
    )
    server = make_stub_server(stub, args.host, args.port, web=web)
    shown = "127.0.0.1" if args.host in ("0.0.0.0", "") else args.host
    print(f"WhatsApp simulator: open http://{shown}:{args.port}/ in your browser.", flush=True)
    print(
        f"Graph API stub on the same port: set META_GRAPH_API_BASE_URL={stub.public_url} "
        "for the API and worker. Ctrl+C to stop.",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
