"""The simulator's chat page and its JSON API, over real HTTP."""

import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from devtools.wa_sim import MetaStub, make_stub_server
from devtools.wa_sim_web import WebUI
from tests.test_wa_sim import PHONE, PNID, SECRET, FakeBackend


class Running:
    def __init__(self, url: str, web: WebUI, backend: FakeBackend) -> None:
        self.url = url
        self.web = web
        self.backend = backend

    def get(self, path: str) -> httpx.Response:
        return httpx.get(self.url + path, timeout=10)

    def post(self, path: str, **kwargs: Any) -> httpx.Response:
        return httpx.post(self.url + path, timeout=10, **kwargs)

    def conversation(self) -> list[dict[str, Any]]:
        return self.get(f"/ui/api/messages?phone={PHONE}").json()["messages"]


def _start(tmp_path: Path, secret: str = SECRET) -> tuple[Running, Any]:
    stub = MetaStub(media_dir=tmp_path / "media", public_url="http://placeholder")
    backend = FakeBackend(stub)
    web = WebUI(
        stub=stub,
        api_url="http://api",
        tenant="demo",
        app_secret=secret,
        phone_number_id=PNID,
        default_phone="+91 90000 00001",
        client=httpx.Client(transport=httpx.MockTransport(backend.handler)),
    )
    server = make_stub_server(stub, "127.0.0.1", 0, web=web)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return Running(f"http://127.0.0.1:{server.server_address[1]}", web, backend), server


@pytest.fixture
def ui(tmp_path: Path) -> Iterator[Running]:
    running, server = _start(tmp_path)
    yield running
    server.shutdown()
    server.server_close()


def test_page_and_config(ui: Running) -> None:
    page = ui.get("/")
    assert page.status_code == 200 and "text/html" in page.headers["content-type"]
    assert "WhatsApp simulator" in page.text
    config = ui.get("/ui/api/config").json()
    assert config["tenant"] == "demo" and config["default_phone"] == PHONE
    assert PHONE in config["numbers"]


def test_send_text_and_see_the_conversation(ui: Running) -> None:
    resp = ui.post("/ui/api/send", json={"phone": PHONE, "text": "ghee 10 tin"})
    assert resp.status_code == 200 and resp.json()["status"] == "sent"
    assert ui.backend.events[-1].text_body == "ghee 10 tin"

    first, reply = ui.conversation()
    assert first["from"] == "customer" and first["body"] == "ghee 10 tin"
    assert reply["from"] == "bot" and reply["kind"] == "buttons"
    assert reply["body"] == "Summary for: ghee 10 tin"
    assert [o["title"] for o in reply["options"]] == ["Confirm"]


def test_tap_a_button(ui: Running) -> None:
    ui.post("/ui/api/send", json={"phone": PHONE, "text": "hi"})
    summary = ui.conversation()[-1]
    resp = ui.post("/ui/api/tap", json={"phone": PHONE, "id": summary["id"], "index": 0})
    assert resp.json()["kind"] == "tap" and resp.json()["body"] == "Confirm"
    assert ui.backend.events[-1].interactive_reply_id == "confirm:1"
    assert ui.conversation()[-1]["body"] == "Order ORD-1 is confirmed."


def test_tap_on_unknown_message_is_refused(ui: Running) -> None:
    resp = ui.post("/ui/api/tap", json={"phone": PHONE, "id": "wamid.nope", "index": 0})
    assert resp.status_code == 400 and "no longer exists" in resp.json()["error"]


def test_attach_a_voice_note(ui: Running) -> None:
    resp = ui.post(
        "/ui/api/media",
        data={"phone": PHONE, "kind": "audio", "caption": ""},
        files={"file": ("order.ogg", b"OggS voice", "audio/ogg")},
    )
    sent = resp.json()
    assert resp.status_code == 200 and sent["kind"] == "audio"
    assert sent["mime_type"].startswith("audio/ogg")
    event = ui.backend.events[-1]
    assert event.message_type == "audio" and event.media_id == sent["media_id"]
    served = ui.get(sent["media_url"])
    assert served.content == b"OggS voice"


def test_photo_caption(ui: Running) -> None:
    ui.post(
        "/ui/api/media",
        data={"phone": PHONE, "kind": "image", "caption": "aaj ka order"},
        files={"file": ("list.jpg", b"\xff\xd8jpeg", "image/jpeg")},
    )
    event = ui.backend.events[-1]
    assert event.message_type == "image" and event.text_body == "aaj ka order"


def test_resend_is_marked_duplicate(ui: Running) -> None:
    ui.post("/ui/api/send", json={"phone": PHONE, "text": "hi"})
    resp = ui.post("/ui/api/resend", json={"phone": PHONE})
    assert resp.json()["status"] == "duplicate"
    assert len(ui.backend.events) == 1


def test_clear_hides_earlier_messages(ui: Running) -> None:
    ui.post("/ui/api/send", json={"phone": PHONE, "text": "hi"})
    ui.post("/ui/api/clear", json={"phone": PHONE})
    assert ui.conversation() == []


def test_missing_number_and_text_are_explained(ui: Running) -> None:
    resp = ui.post("/ui/api/send", json={"phone": "", "text": "hi"})
    assert resp.status_code == 400 and "number" in resp.json()["error"]
    resp = ui.post("/ui/api/send", json={"phone": PHONE, "text": "  "})
    assert resp.status_code == 400


def test_wrong_secret_shows_why(tmp_path: Path) -> None:
    running, server = _start(tmp_path, secret="not-the-secret")
    try:
        sent = running.post("/ui/api/send", json={"phone": PHONE, "text": "hi"}).json()
        assert sent["status"] == "error" and "app secret" in sent["error"]
    finally:
        server.shutdown()
        server.server_close()


def test_bot_documents_link_to_the_saved_file(ui: Running) -> None:
    media_id = ui.web.stub.store_upload(b"%PDF-1.4 bill", "application/pdf", "Bill-1.pdf")
    ui.web.stub.record(
        {
            "messaging_product": "whatsapp",
            "to": PHONE,
            "type": "document",
            "document": {"id": media_id, "filename": "Bill-1.pdf", "caption": "Bill 1"},
        }
    )
    doc = ui.conversation()[-1]
    assert doc["kind"] == "document" and doc["filename"] == "Bill-1.pdf"
    assert ui.get(doc["media_url"]).content == b"%PDF-1.4 bill"


def test_graph_api_stub_still_works_alongside(ui: Running) -> None:
    resp = ui.post(
        "/v22.0/100000000000001/messages",
        json={"messaging_product": "whatsapp", "to": PHONE, "type": "text", "text": {"body": "x"}},
    )
    assert resp.status_code == 200 and resp.json()["messages"][0]["id"].startswith("wamid.")
