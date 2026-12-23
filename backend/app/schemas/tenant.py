import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class SyncAgentCreateRequest(BaseModel):
    device_name: str = Field(..., min_length=2, max_length=200)
    agent_version: str | None = Field(default=None, max_length=32)
    tally_version: str | None = Field(default=None, max_length=64)


class SyncAgentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    tenant_id: uuid.UUID
    device_name: str
    agent_version: str | None
    tally_version: str | None
    last_heartbeat_at: datetime | None
    is_revoked: bool


class SyncAgentProvisionedResponse(BaseModel):
    agent: SyncAgentRead
    device_token: str
