from __future__ import annotations

from datetime import datetime
from typing import List, Optional

from pydantic import BaseModel, ConfigDict


class Token(BaseModel):
    access_token: str
    token_type: str = "bearer"


class UserCreate(BaseModel):
    username: str
    password: str
    display_name: str


class UserOut(BaseModel):
    id: int
    username: str
    display_name: str
    model_config = ConfigDict(from_attributes=True)


class ConversationCreate(BaseModel):
    name: Optional[str] = None
    participant_user_ids: List[int]


class ConversationOut(BaseModel):
    id: int
    name: Optional[str]
    is_group: bool
    model_config = ConfigDict(from_attributes=True)


class MessageCreate(BaseModel):
    content: Optional[str] = None
    media_url: Optional[str] = None


class MessageOut(BaseModel):
    id: int
    conversation_id: int
    sender_id: int
    content: Optional[str]
    media_url: Optional[str]
    created_at: datetime
    model_config = ConfigDict(from_attributes=True)
