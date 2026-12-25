"""The WhatsApp simulator speaks the same formats as Meta and as the backend.

Webhooks it sends are read with the backend's own parser and signature check; its Graph API
stub is driven by the backend's own MetaWhatsAppClient over real HTTP.
"""

import io
import json
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.integrations.whatsapp_client import MetaWhatsAppClient, verify_meta_signature
from app.services.whatsapp_service import extract_inbound_messages
from devtools.wa_sim import (
    Chat,
    MetaStub,
    Option,
    make_stub_server,
    media_message,
    tap_message,
    text_message,
    webhook_payload,
)

PNID = "100000000000001"
SECRET = "sim-app-secret-123"
PHONE = "919000000001"
TOKEN = "sim-access-token"


@pytest.fixture
def stub(tmp_path: Path) -> Iterator[tuple[MetaStub, str]]:
    meta = MetaStub(media_dir=tmp_path / "media", public_url="http://placeholder")
    server = make_stub_server(meta, "127.0.0.1", 0)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    meta.public_url = url
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield meta, url
    server.shutdown()
    server.server_close()


def _parse(message: dict[str, Any], pnid: str = PNID) -> Any:
    payload = webhook_payload(phone_number_id=PNID, sender=PHONE, message=message)
    messages, ignored = extract_inbound_messages(payload, pnid)
    return messages, ignored


def test_text_webhook_is_read_by_the_backend() -> None:
    [msg], ignored = _parse(text_message("ghee 10 tin"))
    assert ignored == 0
    assert msg.sender_phone == PHONE
    assert msg.message_type == "text" and msg.text_body == "ghee 10 tin"
    assert msg.meta_message_id.startswith("wamid.")


def test_taps_on_buttons_and_list_rows_carry_the_reply_id() -> None:
    [button], _ = _parse(tap_message(Option("confirm:abc", "Confirm", "button")))
    assert button.message_type == "interactive"
    assert button.interactive_reply_id == "confirm:abc" and button.text_body == "Confirm"

    [row], _ = _parse(tap_message(Option("menu:balance", "My balance", "row", "Outstanding")))
    assert row.interactive_reply_id == "menu:balance"


def test_media_webhooks() -> None:
    [voice], _ = _parse(media_message("audio", "m1", "audio/ogg", caption=None, filename="a.ogg"))
    assert voice.message_type == "audio" and voice.media_id == "m1"
    [photo], _ = _parse(
        media_message("image", "m2", "image/jpeg", caption="aaj ka order", filename="l.jpg")
    )
    assert photo.media_id == "m2" and photo.text_body == "aaj ka order"


def test_other_business_number_is_ignored_by_the_backend() -> None:
    messages, ignored = _parse(text_message("hi"), pnid="999")
    assert messages == [] and ignored == 1


async def test_stub_records_what_the_backend_client_sends(stub: tuple[MetaStub, str]) -> None:
    meta, url = stub
    client = MetaWhatsAppClient(base_url=url, api_version="v22.0")
    common = {"phone_number_id": PNID, "access_token": TOKEN, "to_phone": PHONE}

    await client.send_text_message(**common, body="Namaste!")
    await client.send_reply_buttons(
        **common, body="Place this order?", buttons=[("c:1", "Confirm"), ("x:1", "Cancel")]
    )
    await client.send_list_message(
        **common,
        body="How can we help?",
        button_label="Menu",
        rows=[("menu:order", "Place an order", "Type it"), ("menu:bills", "My bills", "")],
    )
    media_id = await client.upload_media(
        phone_number_id=PNID,
        access_token=TOKEN,
        data=b"%PDF-1.4 bill",
        mime_type="application/pdf",
        filename="bill-12.pdf",
    )
    await client.send_document(
        **common, media_id=media_id, filename="bill-12.pdf", caption="Bill 12"
    )
    await client.send_template_message(
        **common,
        template_name="order_update",
        components=[
            {
                "type": "body",
                "parameters": [
                    {"type": "text", "text": "ORD-1"},
                    {"type": "text", "text": "approved"},
                ],
            }
        ],
    )
    await client.mark_as_read(phone_number_id=PNID, access_token=TOKEN, message_id="wamid.X")

    kinds = [m.kind for m in meta.messages]
    assert kinds == ["text", "buttons", "list", "document", "template"]
    assert meta.reads == ["wamid.X"]
    buttons, menu, doc, tpl = meta.messages[1:]
    assert [o.title for o in buttons.options] == ["Confirm", "Cancel"]
    assert [o.id for o in menu.options] == ["menu:order", "menu:bills"]
    assert Path(doc.saved_to).read_bytes() == b"%PDF-1.4 bill"
    assert tpl.template_params == ["ORD-1", "approved"]


async def test_worker_media_download_is_served(stub: tuple[MetaStub, str]) -> None:
    meta, url = stub
    media_id = meta.add_media(b"OggS voice", "audio/ogg; codecs=opus", "note.ogg")
    client = MetaWhatsAppClient(base_url=url, api_version="v22.0")
    data, mime = await client.download_media(access_token=TOKEN, media_id=media_id)
    assert data == b"OggS voice" and mime.startswith("audio/ogg")


class FakeBackend:
    """Checks the webhook like the API does and answers like the bot, via the stub."""

    def __init__(self, meta: MetaStub) -> None:
        self.meta = meta
        self.events: list[Any] = []

    def handler(self, req: httpx.Request) -> httpx.Response:
        body = req.read()
        if not verify_meta_signature(body, req.headers.get("X-Hub-Signature-256"), SECRET):
            return httpx.Response(403, json={"detail": "Invalid X-Hub-Signature-256 header"})
        messages, ignored = extract_inbound_messages(json.loads(body), PNID)
        seen = {e.meta_message_id for e in self.events}
        new = [m for m in messages if m.meta_message_id not in seen]
        self.events.extend(new)
        for m in new:
            if m.interactive_reply_id == "confirm:1":
                self._send({"type": "text", "text": {"body": "Order ORD-1 is confirmed."}})
            else:
                self._send(
                    {
                        "type": "interactive",
                        "interactive": {
                            "type": "button",
                            "body": {"text": f"Summary for: {m.text_body}"},
                            "action": {
                                "buttons": [
                                    {
                                        "type": "reply",
                                        "reply": {"id": "confirm:1", "title": "Confirm"},
                                    }
                                ]
                            },
                        },
                    }
                )
        return httpx.Response(
            200,
            json={
                "status": "accepted",
                "accepted": len(new),
                "duplicates": len(messages) - len(new),
                "ignored": ignored,
            },
        )

    def _send(self, message: dict[str, Any]) -> None:
        self.meta.record({"messaging_product": "whatsapp", "to": PHONE, **message})


def _chat(meta: MetaStub, backend: FakeBackend, secret: str = SECRET) -> tuple[Chat, io.StringIO]:
    out = io.StringIO()
    chat = Chat(
        stub=meta,
        api_url="http://api",
        tenant="demo",
        app_secret=secret,
        phone_number_id=PNID,
        phone="+91 90000 00001",
        reply_timeout=2,
        quiet=0.05,
        out=out,
        client=httpx.Client(transport=httpx.MockTransport(backend.handler)),
    )
    return chat, out


def test_chat_sends_waits_for_replies_and_taps(stub: tuple[MetaStub, str]) -> None:
    meta, _ = stub
    backend = FakeBackend(meta)
    chat, out = _chat(meta, backend)

    chat.handle("ghee 10 tin")
    assert "Summary for: ghee 10 tin" in out.getvalue()
    assert "[1] Confirm" in out.getvalue()

    chat.handle("/tap 1")
    assert backend.events[-1].interactive_reply_id == "confirm:1"
    assert "Order ORD-1 is confirmed." in out.getvalue()


def test_resend_is_a_duplicate(stub: tuple[MetaStub, str]) -> None:
    meta, _ = stub
    backend = FakeBackend(meta)
    chat, out = _chat(meta, backend)
    chat.handle("hi")
    chat.handle("/resend")
    assert len(backend.events) == 1
    assert "recognised it as a duplicate" in out.getvalue()


def test_wrong_app_secret_is_explained(stub: tuple[MetaStub, str]) -> None:
    meta, _ = stub
    chat, out = _chat(meta, FakeBackend(meta), secret="not-the-secret")
    chat.handle("hi")
    assert "webhook refused (403)" in out.getvalue()
    assert "app secret does not match" in out.getvalue()


def test_voice_note_is_sent_as_downloadable_media(
    stub: tuple[MetaStub, str], tmp_path: Path
) -> None:
    meta, _ = stub
    backend = FakeBackend(meta)
    chat, _ = _chat(meta, backend)
    note = tmp_path / "order.ogg"
    note.write_bytes(b"OggS")
    chat.handle(f"/voice {note}")
    event = backend.events[-1]
    assert event.message_type == "audio"
    assert meta.media[event.media_id][0] == b"OggS"
