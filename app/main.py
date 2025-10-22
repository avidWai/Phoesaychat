from __future__ import annotations

import json
import os
import secrets
from pathlib import Path
from typing import Dict, List, Optional, Set

from fastapi import (
    Body,
    Depends,
    FastAPI,
    File,
    HTTPException,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from .database import Base, engine, get_db
from .auth import create_access_token, get_current_user, get_password_hash, verify_password, decode_access_token
from .models import Block, Conversation, ConversationMember, Message, MessageReaction, User
from .schemas import (
    ConversationCreate,
    ConversationOut,
    MessageCreate,
    MessageOut,
    PresenceOut,
    ReactionIn,
    SearchResults,
    Token,
    UserCreate,
    UserOut,
)


app = FastAPI(title="Viber-like Chat MVP")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Create tables on startup
Base.metadata.create_all(bind=engine)

# Static files
STATIC_DIR = Path(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/", include_in_schema=False)
def serve_index() -> FileResponse:
    index_path = STATIC_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=500, detail="Frontend not built")
    return FileResponse(str(index_path))


# In-memory presence tracking
ONLINE_USERS: Set[int] = set()


# Helpers
def touch_last_seen(db: Session, user_id: int) -> None:
    user = db.query(User).get(user_id)
    if user:
        user.last_seen = func.now()
        db.add(user)
        db.commit()


# Auth endpoints
@app.post("/auth/register", response_model=UserOut)
def register(user_in: UserCreate, db: Session = Depends(get_db)) -> UserOut:
    existing = db.query(User).filter(User.username == user_in.username).first()
    if existing:
        raise HTTPException(status_code=400, detail="Username already taken")
    user = User(
        username=user_in.username,
        display_name=user_in.display_name,
        hashed_password=get_password_hash(user_in.password),
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


@app.post("/auth/login", response_model=Token)
def login(form_data: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)) -> Token:
    user = db.query(User).filter(User.username == form_data.username).first()
    if user is None or not verify_password(form_data.password, user.hashed_password):
        raise HTTPException(status_code=400, detail="Incorrect username or password")
    token = create_access_token({"sub": str(user.id)})
    return Token(access_token=token)


@app.get("/me", response_model=UserOut)
def me(current_user: User = Depends(get_current_user)) -> UserOut:
    return current_user


@app.get("/users", response_model=List[UserOut])
def list_users(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)) -> List[UserOut]:
    users = db.query(User).filter(User.id != current_user.id).order_by(User.display_name.asc()).all()
    return users


@app.post("/conversations", response_model=ConversationOut)
def create_conversation(payload: ConversationCreate, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)) -> ConversationOut:
    # Ensure all users exist
    user_ids = set(payload.participant_user_ids)
    user_ids.add(current_user.id)
    participants = db.query(User).filter(User.id.in_(user_ids)).all()
    if len(participants) != len(user_ids):
        raise HTTPException(status_code=404, detail="One or more users not found")

    # Enforce blocking (no DM or group if any pair is blocked with current_user as sender)
    if len(user_ids) == 2:
        other_id = next(uid for uid in user_ids if uid != current_user.id)
        blocked = (
            db.query(Block)
            .filter(
                or_(
                    and_(Block.blocker_id == current_user.id, Block.blocked_id == other_id),
                    and_(Block.blocker_id == other_id, Block.blocked_id == current_user.id),
                )
            )
            .first()
        )
        if blocked:
            raise HTTPException(status_code=403, detail="Cannot start conversation due to blocking")

    is_group = len(user_ids) > 2
    conversation = Conversation(name=payload.name, is_group=is_group)
    db.add(conversation)
    db.flush()  # get conversation.id

    for u in participants:
        db.add(ConversationMember(conversation_id=conversation.id, user_id=u.id))

    db.commit()
    db.refresh(conversation)
    return conversation


@app.get("/conversations", response_model=List[ConversationOut])
def list_conversations(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)) -> List[ConversationOut]:
    rows = (
        db.query(Conversation, ConversationMember)
        .join(ConversationMember, ConversationMember.conversation_id == Conversation.id)
        .filter(ConversationMember.user_id == current_user.id)
        .all()
    )
    result: List[dict] = []
    for convo, member in rows:
        # unread count
        unread = (
            db.query(Message)
            .filter(
                Message.conversation_id == convo.id,
                or_(member.last_read_at.is_(None), Message.created_at > member.last_read_at),
            )
            .count()
        )
        result.append(
            {
                "id": convo.id,
                "name": convo.name,
                "is_group": convo.is_group,
                "unread_count": unread,
                "is_pinned": bool(member.is_pinned),
            }
        )
    # Order pinned first, then by id desc (newer convos later)
    result.sort(key=lambda r: (not r["is_pinned"], -r["id"]))
    return result


@app.get("/conversations/{conversation_id}/messages", response_model=List[MessageOut])
def get_messages(
    conversation_id: int,
    limit: int = 50,
    before_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> List[MessageOut]:
    # Check membership
    membership = (
        db.query(ConversationMember)
        .filter(ConversationMember.conversation_id == conversation_id, ConversationMember.user_id == current_user.id)
        .first()
    )
    if not membership:
        raise HTTPException(status_code=403, detail="Not a member of this conversation")
    q = db.query(Message).filter(Message.conversation_id == conversation_id)
    if before_id:
        q = q.filter(Message.id < before_id)
    messages = q.order_by(Message.id.desc()).limit(limit).all()

    # Prepare output with reactions
    out: List[dict] = []
    for m in reversed(messages):
        reactions = db.query(MessageReaction).filter(MessageReaction.message_id == m.id).all()
        out.append(
            {
                "id": m.id,
                "conversation_id": m.conversation_id,
                "sender_id": m.sender_id,
                "content": m.content,
                "media_url": m.media_url,
                "created_at": m.created_at,
                "edited_at": m.edited_at,
                "deleted": m.deleted,
                "reactions": [{"emoji": r.emoji, "user_id": r.user_id} for r in reactions],
            }
        )
    return out


# File upload
UPLOADS_DIR = STATIC_DIR / "uploads"
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)


@app.post("/upload")
def upload_file(
    file: UploadFile = File(...), db: Session = Depends(get_db), current_user: User = Depends(get_current_user)
) -> dict:
    ext = Path(file.filename).suffix
    safe_name = f"{secrets.token_hex(16)}{ext}"
    dest = UPLOADS_DIR / safe_name
    with dest.open("wb") as out:
        out.write(file.file.read())
    url_path = f"/static/uploads/{safe_name}"
    return {"url": url_path}


# WebSocket manager
class ConnectionManager:
    def __init__(self) -> None:
        self.active_connections: Dict[int, Set[WebSocket]] = {}
        self.user_connections: Dict[int, Set[WebSocket]] = {}

    async def connect(self, conversation_id: int, user_id: int, websocket: WebSocket) -> None:
        await websocket.accept()
        self.active_connections.setdefault(conversation_id, set()).add(websocket)
        self.user_connections.setdefault(user_id, set()).add(websocket)

    def disconnect(self, conversation_id: int, websocket: WebSocket) -> None:
        conns = self.active_connections.get(conversation_id)
        if conns and websocket in conns:
            conns.remove(websocket)
            if not conns:
                self.active_connections.pop(conversation_id, None)
        # remove from user pools
        for uid, pool in list(self.user_connections.items()):
            if websocket in pool:
                pool.remove(websocket)
            if not pool:
                self.user_connections.pop(uid, None)

    async def broadcast(self, conversation_id: int, message: dict) -> None:
        for connection in list(self.active_connections.get(conversation_id, set())):
            try:
                await connection.send_text(json.dumps(message))
            except Exception:
                # Drop broken connection
                self.disconnect(conversation_id, connection)

    async def broadcast_typing(self, conversation_id: int, payload: dict) -> None:
        for connection in list(self.active_connections.get(conversation_id, set())):
            try:
                await connection.send_text(json.dumps({"type": "typing", **payload}))
            except Exception:
                self.disconnect(conversation_id, connection)


manager = ConnectionManager()


@app.websocket("/ws/conversations/{conversation_id}")
async def websocket_endpoint(websocket: WebSocket, conversation_id: int, db: Session = Depends(get_db)) -> None:
    token = websocket.query_params.get("token")
    if not token:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return
    try:
        payload = decode_access_token(token)
        user_id = int(payload.get("sub"))
    except Exception:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    # Check membership
    membership = (
        db.query(ConversationMember)
        .filter(ConversationMember.conversation_id == conversation_id, ConversationMember.user_id == user_id)
        .first()
    )
    if not membership:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    await manager.connect(conversation_id, user_id, websocket)
    ONLINE_USERS.add(user_id)
    touch_last_seen(db, user_id)

    try:
        while True:
            data = await websocket.receive_text()
            try:
                payload = json.loads(data)
            except json.JSONDecodeError:
                continue

            event_type = payload.get("type") or "message"

            # typing indicator
            if event_type == "typing":
                await manager.broadcast_typing(
                    conversation_id,
                    {"conversation_id": conversation_id, "user_id": user_id},
                )
                continue

            # mark read
            if event_type == "read":
                member = (
                    db.query(ConversationMember)
                    .filter(
                        ConversationMember.conversation_id == conversation_id,
                        ConversationMember.user_id == user_id,
                    )
                    .first()
                )
                if member:
                    member.last_read_at = func.now()
                    db.add(member)
                    db.commit()
                continue

            if event_type == "edit":
                msg_id = int(payload.get("message_id"))
                content = payload.get("content")
                message = db.query(Message).get(msg_id)
                if not message or message.sender_id != user_id:
                    continue
                message.content = content
                message.edited_at = func.now()
                db.add(message)
                db.commit()
                await manager.broadcast(
                    conversation_id,
                    {
                        "type": "message_update",
                        "id": message.id,
                        "conversation_id": conversation_id,
                        "sender_id": user_id,
                        "content": message.content,
                        "media_url": message.media_url,
                        "created_at": message.created_at.isoformat(),
                        "edited_at": message.edited_at.isoformat() if message.edited_at else None,
                        "deleted": message.deleted,
                    },
                )
                continue

            if event_type == "delete":
                msg_id = int(payload.get("message_id"))
                message = db.query(Message).get(msg_id)
                if not message or message.sender_id != user_id:
                    continue
                message.deleted = True
                message.content = None
                message.media_url = None
                db.add(message)
                db.commit()
                await manager.broadcast(
                    conversation_id,
                    {
                        "type": "message_update",
                        "id": message.id,
                        "conversation_id": conversation_id,
                        "sender_id": user_id,
                        "content": None,
                        "media_url": None,
                        "created_at": message.created_at.isoformat(),
                        "edited_at": message.edited_at.isoformat() if message.edited_at else None,
                        "deleted": True,
                    },
                )
                continue

            # default: new message
            content: Optional[str] = payload.get("content")
            media_url: Optional[str] = payload.get("media_url")

            # Block enforcement: prevent message if any member blocked the sender or sender blocked any member
            other_member_ids = [m.user_id for m in db.query(ConversationMember).filter(ConversationMember.conversation_id == conversation_id).all() if m.user_id != user_id]
            if other_member_ids:
                blocked = (
                    db.query(Block)
                    .filter(
                        or_(
                            and_(Block.blocker_id == user_id, Block.blocked_id.in_(other_member_ids)),
                            and_(Block.blocker_id.in_(other_member_ids), Block.blocked_id == user_id),
                        )
                    )
                    .first()
                )
                if blocked:
                    # send error to sender only
                    try:
                        await websocket.send_text(json.dumps({"type": "error", "message": "You cannot message this user"}))
                    except Exception:
                        pass
                    continue

            # Persist message
            message = Message(conversation_id=conversation_id, sender_id=user_id, content=content, media_url=media_url)
            db.add(message)
            db.commit()
            db.refresh(message)

            await manager.broadcast(
                conversation_id,
                {
                    "type": "message",
                    "id": message.id,
                    "conversation_id": conversation_id,
                    "sender_id": user_id,
                    "content": content,
                    "media_url": media_url,
                    "created_at": message.created_at.isoformat(),
                    "edited_at": None,
                    "deleted": False,
                },
            )
    except WebSocketDisconnect:
        manager.disconnect(conversation_id, websocket)
        ONLINE_USERS.discard(user_id)
        touch_last_seen(db, user_id)


# Read receipts via HTTP
@app.post("/conversations/{conversation_id}/read")
def mark_read(conversation_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)) -> dict:
    member = (
        db.query(ConversationMember)
        .filter(
            ConversationMember.conversation_id == conversation_id,
            ConversationMember.user_id == current_user.id,
        )
        .first()
    )
    if not member:
        raise HTTPException(status_code=403, detail="Not a member")
    member.last_read_at = func.now()
    db.add(member)
    db.commit()
    return {"ok": True}


# Pin/unpin conversation
@app.post("/conversations/{conversation_id}/pin")
def pin_conversation(conversation_id: int, body: dict = Body(...), db: Session = Depends(get_db), current_user: User = Depends(get_current_user)) -> dict:
    pinned = bool(body.get("pinned", True))
    member = (
        db.query(ConversationMember)
        .filter(
            ConversationMember.conversation_id == conversation_id,
            ConversationMember.user_id == current_user.id,
        )
        .first()
    )
    if not member:
        raise HTTPException(status_code=403, detail="Not a member")
    member.is_pinned = pinned
    db.add(member)
    db.commit()
    return {"ok": True, "pinned": pinned}


# Profile update
@app.patch("/me", response_model=UserOut)
def update_profile(body: dict = Body(...), db: Session = Depends(get_db), current_user: User = Depends(get_current_user)) -> UserOut:
    avatar_url = body.get("avatar_url")
    status_text = body.get("status_text")
    if avatar_url is not None:
        current_user.avatar_url = avatar_url
    if status_text is not None:
        current_user.status_text = status_text
    db.add(current_user)
    db.commit()
    db.refresh(current_user)
    return current_user


# Reactions
@app.post("/messages/{message_id}/reactions")
def add_reaction(message_id: int, body: ReactionIn, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)) -> dict:
    msg = db.query(Message).get(message_id)
    if not msg:
        raise HTTPException(status_code=404, detail="Message not found")
    exists = (
        db.query(MessageReaction)
        .filter(
            MessageReaction.message_id == message_id,
            MessageReaction.user_id == current_user.id,
            MessageReaction.emoji == body.emoji,
        )
        .first()
    )
    if exists:
        return {"ok": True}
    react = MessageReaction(message_id=message_id, user_id=current_user.id, emoji=body.emoji)
    db.add(react)
    db.commit()
    # broadcast reaction event
    awaitable = manager.broadcast(
        msg.conversation_id,
        {
            "type": "reaction",
            "message_id": message_id,
            "user_id": current_user.id,
            "emoji": body.emoji,
        },
    )
    # Fire and forget in sync path
    try:
        import anyio

        anyio.from_thread.run(anyio.lowlevel.throw_cancelled)  # no-op to ensure anyio available
    except Exception:
        pass
    return {"ok": True}


@app.delete("/messages/{message_id}/reactions")
def remove_reaction(message_id: int, emoji: str, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)) -> dict:
    react = (
        db.query(MessageReaction)
        .filter(
            MessageReaction.message_id == message_id,
            MessageReaction.user_id == current_user.id,
            MessageReaction.emoji == emoji,
        )
        .first()
    )
    if react:
        db.delete(react)
        db.commit()
        # broadcast reaction removal
        try:
            awaitable = manager.broadcast(
                db.query(Message).get(message_id).conversation_id,
                {"type": "reaction", "message_id": message_id, "user_id": current_user.id, "emoji": emoji, "removed": True},
            )
        except Exception:
            pass
    return {"ok": True}


# Search
@app.get("/search", response_model=SearchResults)
def search(q: str, limit: int = 50, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)) -> SearchResults:
    conv_ids = [cm.conversation_id for cm in db.query(ConversationMember).filter(ConversationMember.user_id == current_user.id).all()]
    if not conv_ids:
        return {"messages": []}
    msgs = (
        db.query(Message)
        .filter(Message.conversation_id.in_(conv_ids), Message.content.isnot(None), Message.content.ilike(f"%{q}%"))
        .order_by(Message.created_at.desc())
        .limit(limit)
        .all()
    )
    results: List[dict] = []
    for m in msgs:
        results.append(
            {
                "id": m.id,
                "conversation_id": m.conversation_id,
                "sender_id": m.sender_id,
                "content": m.content,
                "media_url": m.media_url,
                "created_at": m.created_at,
                "edited_at": m.edited_at,
                "deleted": m.deleted,
                "reactions": [],
            }
        )
    return {"messages": results}


# Blocking
@app.post("/block/{user_id}")
def block_user(user_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)) -> dict:
    if user_id == current_user.id:
        raise HTTPException(status_code=400, detail="Cannot block yourself")
    exists = (
        db.query(Block)
        .filter(Block.blocker_id == current_user.id, Block.blocked_id == user_id)
        .first()
    )
    if exists:
        return {"ok": True}
    db.add(Block(blocker_id=current_user.id, blocked_id=user_id))
    db.commit()
    return {"ok": True}


@app.delete("/block/{user_id}")
def unblock_user(user_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)) -> dict:
    row = (
        db.query(Block)
        .filter(Block.blocker_id == current_user.id, Block.blocked_id == user_id)
        .first()
    )
    if row:
        db.delete(row)
        db.commit()
    return {"ok": True}


# Presence
@app.get("/presence", response_model=List[PresenceOut])
def presence(ids: Optional[str] = None, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)) -> List[PresenceOut]:
    result: List[dict] = []
    id_list: List[int]
    if ids:
        id_list = [int(x) for x in ids.split(",") if x.strip()]
    else:
        id_list = [u.id for u in db.query(User).all()]
    users = db.query(User).filter(User.id.in_(id_list)).all()
    for u in users:
        result.append({"user_id": u.id, "online": u.id in ONLINE_USERS, "last_seen": u.last_seen})
    return result


# Health endpoint
@app.get("/health", tags=["health"]) 
def health() -> dict:
    return {"status": "ok"}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host="0.0.0.0", port=int(os.getenv("PORT", "8000")), reload=False)
