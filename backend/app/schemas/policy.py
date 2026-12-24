import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class StorePolicyCreate(BaseModel):
    title: str = Field(..., min_length=2, max_length=200)
    content: str = Field(..., min_length=2, max_length=5000)


class StorePolicyUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=2, max_length=200)
    content: str | None = Field(default=None, min_length=2, max_length=5000)
    is_active: bool | None = None


class StorePolicyRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    title: str
    content: str
    is_active: bool
    has_embedding: bool
    updated_at: datetime
