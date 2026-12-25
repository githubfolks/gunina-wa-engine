from urllib.parse import urlsplit

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


class AgentSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    cloud_api_base_url: str = Field(..., min_length=1)
    sync_agent_token: str = Field(..., min_length=10)

    tally_xml_url: str = "http://127.0.0.1:9000"
    tally_company_name: str = Field(..., min_length=1)
    tally_sales_ledger_name: str = "Sales"
    tally_default_godown: str = "Main Location"
    # Only for Tally reached through the Gunina Tally gateway (TallyPrime Cloud Access): sent
    # as "Authorization: Bearer ..." on every Tally request. Leave empty for a local Tally.
    tally_gateway_token: str | None = Field(default=None, min_length=32)

    sync_interval_seconds: int = 300
    # Sales invoices dated within this many days are re-sent every cycle.
    invoice_lookback_days: int = Field(default=7, ge=1, le=90)
    sqlite_db_path: str = "./sync_agent_queue.sqlite3"
    http_timeout_seconds: float = 20.0

    @field_validator("tally_gateway_token", mode="before")
    @classmethod
    def _empty_token_is_none(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @model_validator(mode="after")
    def _gateway_token_needs_https(self) -> "AgentSettings":
        url = urlsplit(self.tally_xml_url)
        if self.tally_gateway_token and url.scheme != "https" and url.hostname not in _LOCAL_HOSTS:
            raise ValueError(
                "TALLY_GATEWAY_TOKEN is only sent over https: set TALLY_XML_URL to the "
                "gateway's https:// address"
            )
        return self
