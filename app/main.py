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
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy.orm import Session

from .database import Base, engine, get_db
from .auth import create_access_token, get_current_user, get_password_hash, verify_password, decode_access_token
from .models import Conversation, ConversationMember, Message, User, UserProfile, UserSettings
from .schemas import (
    ConversationCreate,
    ConversationOut,
    MessageCreate,
    MessageOut,
    Token,
    UserCreate,
    UserOut,
    ProfileOut,
    ProfileUpdate,
    SettingsOut,
    SettingsUpdate,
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
    # Initialize profile and settings
    db.add(UserProfile(user_id=user.id))
    db.add(UserSettings(user_id=user.id))
    db.commit()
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


# Profile endpoints
@app.get("/me/profile", response_model=ProfileOut)
def get_profile(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> ProfileOut:
    # Ensure profile exists (migration-lite for existing users)
    profile = db.query(UserProfile).filter(UserProfile.user_id == current_user.id).first()
    if profile is None:
        profile = UserProfile(user_id=current_user.id)
        db.add(profile)
        db.commit()
        db.refresh(profile)
    return ProfileOut(display_name=current_user.display_name, bio=profile.bio, avatar_url=profile.avatar_url)


@app.put("/me/profile", response_model=ProfileOut)
def update_profile(payload: ProfileUpdate, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> ProfileOut:
    profile = db.query(UserProfile).filter(UserProfile.user_id == current_user.id).first()
    if profile is None:
        profile = UserProfile(user_id=current_user.id)
        db.add(profile)
        db.flush()

    if payload.display_name is not None:
        current_user.display_name = payload.display_name
    if payload.bio is not None:
        profile.bio = payload.bio
    if payload.avatar_url is not None:
        profile.avatar_url = payload.avatar_url

    db.add(current_user)
    db.add(profile)
    db.commit()
    db.refresh(current_user)
    db.refresh(profile)
    return ProfileOut(display_name=current_user.display_name, bio=profile.bio, avatar_url=profile.avatar_url)


# Settings endpoints
@app.get("/me/settings", response_model=SettingsOut)
def get_settings(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> SettingsOut:
    settings = db.query(UserSettings).filter(UserSettings.user_id == current_user.id).first()
    if settings is None:
        settings = UserSettings(user_id=current_user.id)
        db.add(settings)
        db.commit()
        db.refresh(settings)
    return settings


@app.put("/me/settings", response_model=SettingsOut)
def update_settings(payload: SettingsUpdate, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> SettingsOut:
    settings = db.query(UserSettings).filter(UserSettings.user_id == current_user.id).first()
    if settings is None:
        settings = UserSettings(user_id=current_user.id)
        db.add(settings)
        db.flush()

    if payload.theme is not None:
        settings.theme = payload.theme
    if payload.language is not None:
        settings.language = payload.language
    if payload.notifications_enabled is not None:
        settings.notifications_enabled = payload.notifications_enabled

    db.add(settings)
    db.commit()
    db.refresh(settings)
    return settings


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
    conversations = (
        db.query(Conversation)
        .join(ConversationMember, ConversationMember.conversation_id == Conversation.id)
        .filter(ConversationMember.user_id == current_user.id)
        .order_by(Conversation.created_at.desc())
        .all()
    )
    return conversations


@app.get("/conversations/{conversation_id}/messages", response_model=List[MessageOut])
def get_messages(conversation_id: int, limit: int = 50, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)) -> List[MessageOut]:
    # Check membership
    membership = (
        db.query(ConversationMember)
        .filter(ConversationMember.conversation_id == conversation_id, ConversationMember.user_id == current_user.id)
        .first()
    )
    if not membership:
        raise HTTPException(status_code=403, detail="Not a member of this conversation")
    messages = (
        db.query(Message)
        .filter(Message.conversation_id == conversation_id)
        .order_by(Message.created_at.desc())
        .limit(limit)
        .all()
    )
    return list(reversed(messages))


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

    async def connect(self, conversation_id: int, websocket: WebSocket) -> None:
        await websocket.accept()
        self.active_connections.setdefault(conversation_id, set()).add(websocket)

    def disconnect(self, conversation_id: int, websocket: WebSocket) -> None:
        conns = self.active_connections.get(conversation_id)
        if conns and websocket in conns:
            conns.remove(websocket)
            if not conns:
                self.active_connections.pop(conversation_id, None)

    async def broadcast(self, conversation_id: int, message: dict) -> None:
        for connection in list(self.active_connections.get(conversation_id, set())):
            try:
                await connection.send_text(json.dumps(message))
            except Exception:
                # Drop broken connection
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

    await manager.connect(conversation_id, websocket)

    try:
        while True:
            data = await websocket.receive_text()
            try:
                payload = json.loads(data)
            except json.JSONDecodeError:
                continue
            content: Optional[str] = payload.get("content")
            media_url: Optional[str] = payload.get("media_url")

            # Persist message
            message = Message(conversation_id=conversation_id, sender_id=user_id, content=content, media_url=media_url)
            db.add(message)
            db.commit()
            db.refresh(message)

            await manager.broadcast(
                conversation_id,
                {
                    "id": message.id,
                    "conversation_id": conversation_id,
                    "sender_id": user_id,
                    "content": content,
                    "media_url": media_url,
                    "created_at": message.created_at.isoformat(),
                },
            )
    except WebSocketDisconnect:
        manager.disconnect(conversation_id, websocket)


# Health endpoint
@app.get("/health", tags=["health"]) 
def health() -> dict:
    return {"status": "ok"}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host="0.0.0.0", port=int(os.getenv("PORT", "8000")), reload=False)
