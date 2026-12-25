"""Chat with the WhatsApp bot from a terminal, without Meta or a phone.

Two halves, run in one process:

* **Customer side.** What you type is sent to the backend's webhook
  (``/api/v1/webhooks/whatsapp/<tenant>``) in Meta's webhook format, signed with the tenant's
  app secret exactly as Meta signs it. Text, taps on reply buttons and list rows, voice notes,
  photos and documents are supported.
* **Meta side.** A stub of the Graph API (point ``META_GRAPH_API_BASE_URL`` at it) receives
  everything the bot sends: text, buttons, lists, documents (saved to disk) and templates, and
  prints it as a chat. It also serves the files you send, so the worker's media download runs
  for real.

The AI services (Gemini, Sarvam) are not simulated: orders, voice notes and photos still need
their keys. Menu taps, CONFIRM / CANCEL, STOP / START and language changes do not.

Run ``uv run python -m devtools.wa_sim --help``. See devtools/README.md.
"""

from __future__ import annotations

import argparse
import email.parser
import email.policy
import hashlib
import hmac
import itertools
import json
import mimetypes
import os
import re
import shlex
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, TextIO

import httpx

DEFAULT_PHONE_NUMBER_ID = "100000000000001"


# ---- customer side: webhook payloads ------------------------------------------------


def _wamid() -> str:
    return f"wamid.SIM{uuid.uuid4().hex.upper()}"


def webhook_payload(
    *, phone_number_id: str, sender: str, message: dict[str, Any], name: str = "Sim Customer"
) -> dict[str, Any]:
    """Wrap one message the way Meta's WhatsApp Cloud API webhook delivers it."""
    message = {
        "from": sender,
        "id": _wamid(),
        "timestamp": str(int(time.time())),
        **message,
    }
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "SIM-WABA",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {
                                "display_phone_number": "15550000000",
                                "phone_number_id": phone_number_id,
                            },
                            "contacts": [{"profile": {"name": name}, "wa_id": sender}],
                            "messages": [message],
                        },
                    }
                ],
            }
        ],
    }


def text_message(body: str) -> dict[str, Any]:
    return {"type": "text", "text": {"body": body}}


def tap_message(option: Option, context_id: str | None = None) -> dict[str, Any]:
    kind = "list_reply" if option.kind == "row" else "button_reply"
    chosen = {"id": option.id, "title": option.title}
    if option.description:
        chosen["description"] = option.description
    msg: dict[str, Any] = {"type": "interactive", "interactive": {"type": kind, kind: chosen}}
    if context_id:
        msg["context"] = {"id": context_id}
    return msg


def media_message(
    kind: str, media_id: str, mime_type: str, *, caption: str | None, filename: str
) -> dict[str, Any]:
    media: dict[str, Any] = {"id": media_id, "mime_type": mime_type}
    if kind == "audio":
        media["voice"] = True
    if kind == "document":
        media["filename"] = filename
    if caption and kind in ("image", "document"):
        media["caption"] = caption
    return {"type": kind, kind: media}


def sign(body: bytes, app_secret: str) -> str:
    digest = hmac.new(app_secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


# ---- Meta side: what the bot sent ---------------------------------------------------


@dataclass
class Option:
    """A reply button or list row the customer can tap."""

    id: str
    title: str
    kind: str  # "button" or "row"
    description: str = ""


@dataclass
class OutboundMessage:
    """One message the bot sent, as the customer's phone would show it."""

    wamid: str
    to: str
    kind: str  # text, buttons, list, document, template
    body: str = ""
    options: list[Option] = field(default_factory=list)
    list_button: str = ""
    filename: str = ""
    saved_to: str = ""
    template: str = ""
    template_language: str = ""
    template_params: list[str] = field(default_factory=list)
    media_id: str = ""
    raw: dict[str, Any] = field(default_factory=dict)
    at: float = field(default_factory=time.time)


def parse_outbound(payload: dict[str, Any], media_files: dict[str, Path]) -> OutboundMessage:
    """Read a Graph API ``/messages`` request body into an OutboundMessage."""
    wamid = _wamid()
    to = str(payload.get("to") or "")
    kind = payload.get("type")
    if kind == "text":
        body = (payload.get("text") or {}).get("body", "")
        return OutboundMessage(wamid, to, "text", body=body, raw=payload)
    if kind == "interactive":
        inter = payload.get("interactive") or {}
        body = (inter.get("body") or {}).get("text", "")
        action = inter.get("action") or {}
        if inter.get("type") == "button":
            options = [
                Option(b["reply"]["id"], b["reply"]["title"], "button")
                for b in action.get("buttons") or []
            ]
            return OutboundMessage(wamid, to, "buttons", body=body, options=options, raw=payload)
        options = [
            Option(r["id"], r["title"], "row", r.get("description", ""))
            for s in action.get("sections") or []
            for r in s.get("rows") or []
        ]
        return OutboundMessage(
            wamid,
            to,
            "list",
            body=body,
            options=options,
            list_button=action.get("button", ""),
            raw=payload,
        )
    if kind == "document":
        doc = payload.get("document") or {}
        saved = media_files.get(str(doc.get("id")))
        return OutboundMessage(
            wamid,
            to,
            "document",
            body=doc.get("caption", ""),
            filename=doc.get("filename", ""),
            saved_to=str(saved) if saved else "",
            media_id=str(doc.get("id") or ""),
            raw=payload,
        )
    if kind == "template":
        tpl = payload.get("template") or {}
        params = [
            str(p.get("text", ""))
            for comp in tpl.get("components") or []
            for p in comp.get("parameters") or []
        ]
        return OutboundMessage(
            wamid,
            to,
            "template",
            template=tpl.get("name", ""),
            template_language=(tpl.get("language") or {}).get("code", ""),
            template_params=params,
            raw=payload,
        )
    return OutboundMessage(wamid, to, str(kind), body=json.dumps(payload), raw=payload)


def render(msg: OutboundMessage) -> str:
    """The message as text for the terminal, options numbered for /tap."""
    lines: list[str] = []
    if msg.kind == "template":
        lines.append(f"[template {msg.template} ({msg.template_language})]")
        if msg.template_params:
            lines.append("  params: " + ", ".join(msg.template_params))
        return "\n".join(lines)
    if msg.kind == "document":
        lines.append(f"[document {msg.filename}]" + (f" {msg.body}" if msg.body else ""))
        if msg.saved_to:
            lines.append(f"  saved to {msg.saved_to}")
        return "\n".join(lines)
    lines.extend(msg.body.splitlines() or [""])
    if msg.kind == "buttons":
        lines.append("  " + "   ".join(f"[{i}] {o.title}" for i, o in enumerate(msg.options, 1)))
    elif msg.kind == "list":
        lines.append(f"  ({msg.list_button}, tap with /tap N)")
        for i, o in enumerate(msg.options, 1):
            desc = f" - {o.description}" if o.description else ""
            lines.append(f"  [{i}] {o.title}{desc}")
    return "\n".join(lines)


class MetaStub:
    """In-memory Graph API: records outbound messages, stores and serves media."""

    def __init__(self, *, media_dir: Path, public_url: str) -> None:
        self.media_dir = media_dir
        self.public_url = public_url.rstrip("/")
        self.messages: list[OutboundMessage] = []
        self.media: dict[str, tuple[bytes, str, str]] = {}  # id -> (data, mime, filename)
        self.media_files: dict[str, Path] = {}
        self.reads: list[str] = []
        self.changed = threading.Condition()
        self.listeners: list[Any] = []
        self._ids = itertools.count(1)

    def add_media(self, data: bytes, mime_type: str, filename: str) -> str:
        media_id = f"sim-media-{next(self._ids)}"
        self.media[media_id] = (data, mime_type, filename)
        return media_id

    def record(self, payload: dict[str, Any]) -> dict[str, Any]:
        if payload.get("status") == "read":
            self.reads.append(str(payload.get("message_id")))
            return {"success": True}
        msg = parse_outbound(payload, self.media_files)
        with self.changed:
            self.messages.append(msg)
            self.changed.notify_all()
        for listener in self.listeners:
            listener(msg)
        return {
            "messaging_product": "whatsapp",
            "contacts": [{"input": msg.to, "wa_id": msg.to}],
            "messages": [{"id": msg.wamid}],
        }

    def store_upload(self, data: bytes, mime_type: str, filename: str) -> str:
        media_id = self.add_media(data, mime_type, filename)
        self.media_dir.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", filename or media_id)
        path = self.media_dir / f"{media_id}-{safe}"
        path.write_bytes(data)
        self.media_files[media_id] = path
        return media_id

    def wait_for_replies(
        self, to: str, after: int, *, timeout: float, quiet: float
    ) -> list[OutboundMessage]:
        """Messages to ``to`` sent after index ``after``: waits for the first one, then until
        none has arrived for ``quiet`` seconds (the bot often sends two in a row)."""
        deadline = time.monotonic() + timeout
        with self.changed:
            while True:
                new = [m for m in self.messages[after:] if m.to == to]
                now = time.monotonic()
                if now >= deadline:
                    return new
                if new:
                    count = len(new)
                    self.changed.wait(min(quiet, deadline - now))
                    if len([m for m in self.messages[after:] if m.to == to]) == count:
                        return new
                else:
                    self.changed.wait(deadline - now)


def _multipart(body: bytes, content_type: str) -> tuple[bytes, str, str]:
    """The ``file`` part of a multipart upload: (data, mime type, filename)."""
    parser = email.parser.BytesParser(policy=email.policy.HTTP)
    message = parser.parsebytes(f"Content-Type: {content_type}\r\n\r\n".encode() + body)
    for part in message.iter_parts():
        if part.get_param("name", header="content-disposition") == "file":
            data = part.get_payload(decode=True) or b""
            return data, part.get_content_type(), part.get_filename() or "file"
    raise ValueError("no file part in upload")


def make_stub_server(stub: MetaStub, host: str, port: int, web: Any = None) -> ThreadingHTTPServer:
    """The Graph API stub; with ``web`` (a ``wa_sim_web.WebUI``) it also serves the chat page
    at ``/`` and its API under ``/ui/``."""

    class Handler(BaseHTTPRequestHandler):
        server_version = "MetaGraphStub/1.0"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

        def _json(self, status: int, payload: Any) -> None:
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _body(self) -> bytes:
            return self.rfile.read(int(self.headers.get("Content-Length") or 0))

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split("?")[0].rstrip("/")
            if web is not None and path.startswith("/ui/"):
                web.handle_post(self, path)
                return
            body = self._body()
            if path.endswith("/messages"):
                self._json(200, stub.record(json.loads(body or b"{}")))
            elif path.endswith("/media"):
                try:
                    data, mime, filename = _multipart(body, self.headers["Content-Type"] or "")
                except ValueError as exc:
                    self._json(400, {"error": {"message": str(exc)}})
                    return
                self._json(200, {"id": stub.store_upload(data, mime, filename)})
            else:
                self._json(404, {"error": {"message": f"unknown path {path}"}})

        def do_GET(self) -> None:  # noqa: N802
            path, _, query = self.path.partition("?")
            path = path.rstrip("/")
            if web is not None and (path == "" or path.startswith("/ui")):
                web.handle_get(self, path, query)
                return
            if path.startswith("/_media/"):
                found = stub.media.get(path.rsplit("/", 1)[-1])
                if found is None:
                    self._json(404, {"error": {"message": "unknown media"}})
                    return
                data, mime, _ = found
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            if path == "/_sim/messages":
                self._json(200, [m.raw for m in stub.messages])
                return
            media_id = path.rsplit("/", 1)[-1]
            found = stub.media.get(media_id)
            if found is None:
                self._json(404, {"error": {"message": f"unknown media id {media_id}"}})
                return
            data, mime, _ = found
            self._json(
                200,
                {
                    "id": media_id,
                    "url": f"{stub.public_url}/_media/{media_id}",
                    "mime_type": mime,
                    "file_size": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "messaging_product": "whatsapp",
                },
            )

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    return server


# ---- the chat -----------------------------------------------------------------------

HELP = """\
Type a message and press Enter to send it as the customer. Commands:
  /tap N [K]            tap option N of the latest buttons or list (K messages back: 0)
  /voice FILE           send a voice note (.ogg, .mp3, .m4a...)
  /image FILE [caption] send a photo
  /doc FILE [caption]   send a document
  /resend               deliver the last webhook again (Meta retry: must be ignored)
  /phone NUMBER         switch to another customer number
  /wait [SECONDS]       wait for messages the bot sends later (approvals, cancellations)
  /help                 this help
  /quit                 exit"""


class Chat:
    def __init__(
        self,
        *,
        stub: MetaStub,
        api_url: str,
        tenant: str,
        app_secret: str,
        phone_number_id: str,
        phone: str,
        reply_timeout: float = 45.0,
        quiet: float = 2.0,
        out: TextIO = sys.stdout,
        client: httpx.Client | None = None,
    ) -> None:
        self.stub = stub
        self.webhook_url = f"{api_url.rstrip('/')}/api/v1/webhooks/whatsapp/{tenant}"
        self.app_secret = app_secret
        self.phone_number_id = phone_number_id
        self.phone = re.sub(r"\D", "", phone)
        self.reply_timeout = reply_timeout
        self.quiet = quiet
        self.out = out
        self.client = client or httpx.Client(timeout=30)
        self.last_body: bytes | None = None
        self.waiting = False  # True while a command waits for replies (they print there)
        self.at_prompt = False

    # -- output

    def print(self, text: str = "") -> None:
        print(text, file=self.out, flush=True)

    def show(self, msg: OutboundMessage) -> None:
        who = "bot" if msg.to == self.phone else f"bot -> {msg.to}"
        text = render(msg).replace("\n", "\n      ")
        self.print(f"  {who}: {text}")

    def on_message(self, msg: OutboundMessage) -> None:
        """Messages arriving while nothing waits for them (e.g. after a staff action)."""
        if self.waiting and msg.to == self.phone:
            return  # the waiting command shows it
        self.print("")
        self.show(msg)
        if self.at_prompt:
            print(f"{self.phone} > ", end="", file=self.out, flush=True)

    # -- sending

    def post(self, body: bytes) -> dict[str, Any] | None:
        self.last_body = body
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
            self.print(f"  ! backend not reachable at {self.webhook_url}: {exc!r}")
            return None
        if resp.status_code != 200:
            self.print(f"  ! webhook refused ({resp.status_code}): {resp.text[:300]}")
            if resp.status_code == 403:
                self.print("    The app secret does not match the tenant's (WhatsApp page).")
            return None
        ack = resp.json()
        if ack.get("ignored"):
            self.print(
                "  ! the backend ignored the message: does --phone-number-id match the "
                "tenant's phone number ID?"
            )
        elif ack.get("duplicates"):
            self.print("  (delivered again: the backend recognised it as a duplicate)")
        return ack

    def send(self, message: dict[str, Any], *, wait: bool = True) -> list[OutboundMessage]:
        payload = webhook_payload(
            phone_number_id=self.phone_number_id, sender=self.phone, message=message
        )
        return self._deliver(json.dumps(payload).encode(), wait=wait)

    def _deliver(self, body: bytes, *, wait: bool) -> list[OutboundMessage]:
        start = len(self.stub.messages)
        self.waiting = True
        try:
            ack = self.post(body)
            if not ack or not ack.get("accepted") or not wait:
                return []
            replies = self.stub.wait_for_replies(
                self.phone, start, timeout=self.reply_timeout, quiet=self.quiet
            )
        finally:
            self.waiting = False
        for msg in replies:
            self.show(msg)
        if not replies:
            self.print(
                f"  (no reply within {self.reply_timeout:.0f}s: is the worker running, with "
                "META_GRAPH_API_BASE_URL pointing here? Check its log.)"
            )
        return replies

    def send_file(self, kind: str, path: Path, caption: str | None) -> list[OutboundMessage]:
        if not path.is_file():
            self.print(f"  ! no such file: {path}")
            return []
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if kind == "audio" and path.suffix.lower() == ".ogg":
            mime = "audio/ogg; codecs=opus"
        media_id = self.stub.add_media(path.read_bytes(), mime, path.name)
        message = media_message(kind, media_id, mime, caption=caption, filename=path.name)
        return self.send(message)

    def latest_interactive(self, back: int) -> OutboundMessage | None:
        mine = [m for m in self.stub.messages if m.to == self.phone and m.options]
        return mine[-1 - back] if back < len(mine) else None

    # -- commands

    def handle(self, line: str) -> bool:
        """Run one line of input; False means quit."""
        line = line.strip()
        if not line:
            return True
        if not line.startswith("/"):
            self.send(text_message(line))
            return True
        try:
            parts = shlex.split(line)
        except ValueError:
            parts = line.split()
        cmd, args = parts[0].lower(), parts[1:]
        if cmd in ("/quit", "/exit", "/q"):
            return False
        if cmd == "/help":
            self.print(HELP)
        elif cmd == "/tap":
            self._tap(args)
        elif cmd in ("/voice", "/image", "/doc"):
            if not args:
                self.print(f"  usage: {cmd} FILE" + (" [caption]" if cmd != "/voice" else ""))
            else:
                kind = {"/voice": "audio", "/image": "image", "/doc": "document"}[cmd]
                caption = " ".join(args[1:]) or None
                self.send_file(kind, Path(args[0]).expanduser(), caption)
        elif cmd == "/resend":
            if self.last_body is None:
                self.print("  nothing sent yet")
            else:
                self._deliver(self.last_body, wait=False)
        elif cmd == "/phone":
            if not args:
                self.print(f"  current number: {self.phone}")
            else:
                self.phone = re.sub(r"\D", "", args[0])
                self.print(f"  now chatting as {self.phone}")
        elif cmd == "/wait":
            seconds = float(args[0]) if args else self.reply_timeout
            start = len(self.stub.messages)
            self.waiting = True
            try:
                replies = self.stub.wait_for_replies(
                    self.phone, start, timeout=seconds, quiet=self.quiet
                )
            finally:
                self.waiting = False
            for msg in replies:
                self.show(msg)
            if not replies:
                self.print(f"  (nothing in {seconds:.0f}s)")
        else:
            self.print(f"  unknown command {cmd}; /help lists them")
        return True

    def _tap(self, args: list[str]) -> None:
        try:
            number = int(args[0])
            back = int(args[1]) if len(args) > 1 else 0
        except (IndexError, ValueError):
            self.print("  usage: /tap N [K]")
            return
        msg = self.latest_interactive(back)
        if msg is None:
            self.print("  no buttons or list to tap")
            return
        if not 1 <= number <= len(msg.options):
            self.print(f"  choose 1 to {len(msg.options)}")
            return
        option = msg.options[number - 1]
        self.print(f"  (tapped {option.title})")
        self.send(tap_message(option, msg.wamid))

    def repl(self, lines: TextIO = sys.stdin) -> None:
        self.print(f"Chatting as {self.phone} with {self.webhook_url}. /help for commands.")
        while True:
            self.at_prompt = True
            print(f"{self.phone} > ", end="", file=self.out, flush=True)
            line = lines.readline()
            self.at_prompt = False
            if not line or not self.handle(line):
                break


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="python -m devtools.wa_sim",
        description="Chat with the WhatsApp bot without Meta: a customer-side webhook sender "
        "and a Graph API stub for the bot's replies.",
    )
    parser.add_argument(
        "--tenant",
        default=os.environ.get("WA_SIM_TENANT"),
        help="tenant slug (webhook URL; or set WA_SIM_TENANT)",
    )
    parser.add_argument(
        "--phone", help="customer WhatsApp number, e.g. 919000000001 (optional with --web)"
    )
    parser.add_argument(
        "--app-secret",
        default=os.environ.get("WA_SIM_APP_SECRET"),
        help="the tenant's WhatsApp app secret (or set WA_SIM_APP_SECRET)",
    )
    parser.add_argument(
        "--phone-number-id",
        default=os.environ.get("WA_SIM_PHONE_NUMBER_ID") or DEFAULT_PHONE_NUMBER_ID,
        help=f"the tenant's phone number ID (default {DEFAULT_PHONE_NUMBER_ID}; "
        "or set WA_SIM_PHONE_NUMBER_ID)",
    )
    parser.add_argument(
        "--api",
        default=os.environ.get("WA_SIM_API") or "http://127.0.0.1:8000",
        help="backend base URL (or set WA_SIM_API)",
    )
    parser.add_argument("--host", default="127.0.0.1", help="address for the Graph API stub")
    parser.add_argument("--port", type=int, default=9200, help="port for the Graph API stub")
    parser.add_argument(
        "--public-url",
        help="URL the worker uses to reach the stub, for media downloads (default "
        "http://HOST:PORT; with Docker: http://host.docker.internal:PORT)",
    )
    parser.add_argument("--media-dir", type=Path, default=Path("wa_sim_media"))
    parser.add_argument("--timeout", type=float, default=45.0, help="seconds to wait for replies")
    parser.add_argument(
        "--script", type=Path, help="run the lines of this file as input, then exit"
    )
    parser.add_argument(
        "--web", action="store_true", help="open a chat page in the browser instead of the terminal"
    )
    args = parser.parse_args(argv)
    if not args.tenant:
        parser.error("--tenant (or WA_SIM_TENANT) is required")
    if not args.app_secret:
        parser.error("--app-secret (or WA_SIM_APP_SECRET) is required")
    if not args.web and not args.phone:
        parser.error("--phone is required (except with --web)")
    if args.web:
        from devtools.wa_sim_web import serve_web

        serve_web(args)
        return

    stub = MetaStub(
        media_dir=args.media_dir,
        public_url=args.public_url or f"http://{args.host}:{args.port}",
    )
    server = make_stub_server(stub, args.host, args.port)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    chat = Chat(
        stub=stub,
        api_url=args.api,
        tenant=args.tenant,
        app_secret=args.app_secret,
        phone_number_id=args.phone_number_id,
        phone=args.phone,
        reply_timeout=args.timeout,
    )
    stub.listeners.append(chat.on_message)
    chat.print(
        f"Graph API stub on http://{args.host}:{args.port}: set "
        f"META_GRAPH_API_BASE_URL={stub.public_url} for the API and worker."
    )
    try:
        if args.script:
            for line in args.script.read_text(encoding="utf-8").splitlines():
                if line.strip() and not line.lstrip().startswith("#"):
                    chat.print(f"{chat.phone} > {line}")
                    if not chat.handle(line):
                        break
        else:
            chat.repl()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
