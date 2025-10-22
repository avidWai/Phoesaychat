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
    avatar_url: str | None = None
    status_text: str | None = None
    last_seen: datetime | None = None
    model_config = ConfigDict(from_attributes=True)


class ConversationCreate(BaseModel):
    name: Optional[str] = None
    participant_user_ids: List[int]


class ConversationOut(BaseModel):
    id: int
    name: Optional[str]
    is_group: bool
    unread_count: int = 0
    is_pinned: bool = False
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
    edited_at: datetime | None = None
    deleted: bool = False
    reactions: list["ReactionOut"] = []
    model_config = ConfigDict(from_attributes=True)


class PresenceOut(BaseModel):
    user_id: int
    online: bool
    last_seen: datetime | None = None


class ReactionIn(BaseModel):
    emoji: str


class ReactionOut(BaseModel):
    emoji: str
    user_id: int


class SearchResults(BaseModel):
    messages: list[MessageOut]


class ProfileUpdate(BaseModel):
    status_text: str | None = None
    avatar_url: str | None = None


class PinUpdate(BaseModel):
    pinned: bool


class MessageEdit(BaseModel):
    content: str
