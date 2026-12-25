"""TALLY_GATEWAY_TOKEN (Tally through the Gunina Tally gateway) is only sent over https."""

import pytest
from pydantic import ValidationError

from agent.config import AgentSettings

BASE = {"cloud_api_base_url": "https://api.test", "sync_agent_token": "t" * 20,
        "tally_company_name": "Co"}
TOKEN = "g" * 40


def _settings(**kw: object) -> AgentSettings:
    return AgentSettings(_env_file=None, **BASE, **kw)  # type: ignore[call-arg, arg-type]


def test_token_needs_https_except_for_a_local_tally() -> None:
    assert _settings(tally_xml_url="https://gw.example.com/tally/sharma",
                     tally_gateway_token=TOKEN).tally_gateway_token == TOKEN
    assert _settings(tally_xml_url="http://127.0.0.1:9000", tally_gateway_token=TOKEN)
    with pytest.raises(ValidationError, match="only sent over https"):
        _settings(tally_xml_url="http://gw.example.com/tally/sharma", tally_gateway_token=TOKEN)
    with pytest.raises(ValidationError):
        _settings(tally_xml_url="https://gw.example.com", tally_gateway_token="short")
    assert _settings().tally_gateway_token is None  # local Tally: no token
    assert _settings(tally_gateway_token="").tally_gateway_token is None  # empty line in .env
