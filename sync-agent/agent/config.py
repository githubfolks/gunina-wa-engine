from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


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

    sync_interval_seconds: int = 300
    # Sales invoices dated within this many days are re-sent every cycle.
    invoice_lookback_days: int = Field(default=7, ge=1, le=90)
    sqlite_db_path: str = "./sync_agent_queue.sqlite3"
    http_timeout_seconds: float = 20.0
