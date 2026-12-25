"""Order updates after WhatsApp's 24h window: a Hinglish customer gets the tenant's Hinglish
template (with the status in Hinglish) when there is one, otherwise the default template."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

from httpx import AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.order import Conversation
from tests.conftest import FakeMetaAPI
from tests.test_critical_regressions import _login
from tests.test_workflow_regressions import _pending_order, _seed


async def _late(db: AsyncSession) -> None:
    await db.execute(
        update(Conversation).values(last_customer_msg_at=datetime.now(UTC) - timedelta(days=2))
    )
    await db.commit()


async def test_hinglish_customer_gets_the_hinglish_template(
    client: AsyncClient, db_session: AsyncSession, meta_api: FakeMetaAPI, tmp_path: Path
) -> None:
    s = await _seed(db_session, "tpl-hi")
    admin = await _login(client, "tpl-hi", s["admin"].email)
    manager = await _login(client, "tpl-hi", s["manager"].email)
    cfg = await client.put("/api/v1/admin/whatsapp-templates", headers=admin, json={
        "order_update_template": "order_update", "template_language": "en",
        "hinglish_template": "order_update_hinglish", "hinglish_template_language": "hi",
    })
    assert cfg.status_code == 200
    assert cfg.json()["hinglish_template"] == "order_update_hinglish"

    # An English customer: the default template, status in English.
    task = await _pending_order(db_session, s, tmp_path)
    await _late(db_session)
    await client.post(f"/api/v1/tasks/{task.id}/reject", headers=manager)
    sent = meta_api.sent[-1]["template"]
    assert (sent["name"], sent["language"]["code"]) == ("order_update", "en")
    assert sent["components"][0]["parameters"][1]["text"].startswith("could not be approved")

    # A Hinglish customer: the Hinglish template, status in Hinglish.
    s["customer"].reply_language, s["customer"].reply_language_source = "hi", "customer"
    await db_session.commit()
    task = await _pending_order(db_session, s, tmp_path)
    await _late(db_session)
    await client.post(f"/api/v1/tasks/{task.id}/reject", headers=manager)
    sent = meta_api.sent[-1]["template"]
    assert (sent["name"], sent["language"]["code"]) == ("order_update_hinglish", "hi")
    assert sent["components"][0]["parameters"][1]["text"].startswith("approve nahi ho saka")

    # Saving only the default template leaves the Hinglish one as it was; null removes it.
    keep = await client.put("/api/v1/admin/whatsapp-templates", headers=admin,
                            json={"order_update_template": "order_update"})
    assert keep.json()["hinglish_template"] == "order_update_hinglish"
    gone = await client.put("/api/v1/admin/whatsapp-templates", headers=admin, json={
        "order_update_template": "order_update", "hinglish_template": None,
    })
    assert gone.json()["hinglish_template"] is None

    # Without a Hinglish template the Hinglish customer gets the default one.
    task = await _pending_order(db_session, s, tmp_path)
    await _late(db_session)
    await client.post(f"/api/v1/tasks/{task.id}/reject", headers=manager)
    sent = meta_api.sent[-1]["template"]
    assert sent["name"] == "order_update"
    assert sent["components"][0]["parameters"][1]["text"].startswith("could not be approved")
