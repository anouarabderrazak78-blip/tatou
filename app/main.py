from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import uuid
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from itsdangerous import BadSignature, URLSafeSerializer
from pydantic import BaseModel, Field
from pwdlib import PasswordHash
from starlette.middleware.sessions import SessionMiddleware

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("tatou")
ROOT = Path(__file__).resolve().parent.parent
PASSWORD_HASHER = PasswordHash.recommended()


class Credentials(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=8, max_length=128)
    name: str | None = Field(default=None, min_length=1, max_length=40)


class NewRoom(BaseModel):
    name: str = Field(min_length=2, max_length=60)
    visibility: str = "public"


class JoinRoom(BaseModel):
    invite: str | None = Field(default=None, max_length=200)


class RoomSocket:
    def __init__(self, websocket: WebSocket, user_id: str, name: str):
        self.websocket = websocket
        self.user_id = user_id
        self.name = name


class RoomHub:
    def __init__(self) -> None:
        self._rooms: dict[str, list[RoomSocket]] = {}
        self._lock = asyncio.Lock()

    async def add(self, room_id: str, peer: RoomSocket) -> list[dict[str, str]]:
        async with self._lock:
            peers = self._rooms.setdefault(room_id, [])
            if not any(item.user_id == peer.user_id for item in peers):
                peers.append(peer)
            return self._roster(peers)

    async def remove(self, room_id: str, peer: RoomSocket) -> list[dict[str, str]]:
        async with self._lock:
            peers = self._rooms.get(room_id, [])
            self._rooms[room_id] = [item for item in peers if item.websocket is not peer.websocket]
            roster = self._roster(self._rooms[room_id])
            if not self._rooms[room_id]:
                self._rooms.pop(room_id, None)
            return roster

    async def broadcast(
        self, room_id: str, event: dict[str, Any], exclude: WebSocket | None = None
    ) -> None:
        async with self._lock:
            peers = list(self._rooms.get(room_id, []))
        failed: list[RoomSocket] = []
        for peer in peers:
            if peer.websocket is exclude:
                continue
            try:
                await peer.websocket.send_json(event)
            except (WebSocketDisconnect, RuntimeError):
                failed.append(peer)
        for peer in failed:
            await self.remove(room_id, peer)

    async def send_to(self, room_id: str, user_id: str, event: dict[str, Any]) -> None:
        async with self._lock:
            peers = [
                peer
                for peer in self._rooms.get(room_id, [])
                if peer.user_id == user_id
            ]
        for peer in peers:
            try:
                await peer.websocket.send_json(event)
            except (WebSocketDisconnect, RuntimeError):
                await self.remove(room_id, peer)

    @staticmethod
    def _roster(peers: list[RoomSocket]) -> list[dict[str, str]]:
        unique = {peer.user_id: peer.name for peer in peers}
        return [{"id": user_id, "name": name} for user_id, name in unique.items()]


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def make_invite_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def is_web_url(value: str) -> bool:
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
    except ValueError:
        return False
    return (
        parsed.scheme in {"http", "https"}
        and bool(hostname)
        and not parsed.username
        and not parsed.password
    )


def youtube_video_id(value: str) -> str | None:
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or parsed.username or parsed.password:
        return None

    host = (parsed.hostname or "").lower().rstrip(".")
    video_id = None
    if host == "youtu.be":
        video_id = parsed.path.strip("/").split("/", 1)[0]
    elif host in {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}:
        if parsed.path == "/watch":
            video_id = parse_qs(parsed.query).get("v", [None])[0]
        else:
            match = re.fullmatch(r"/(?:embed|live|shorts)/([A-Za-z0-9_-]{11})/?", parsed.path)
            if match:
                video_id = match.group(1)

    return video_id if video_id and re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id) else None


def parse_ice_servers(value: str) -> list[dict[str, Any]]:
    if not value.strip():
        return []
    try:
        servers = json.loads(value)
    except json.JSONDecodeError as error:
        raise ValueError("TATOU_ICE_SERVERS must be a valid JSON array.") from error
    if not isinstance(servers, list) or len(servers) > 8:
        raise ValueError("TATOU_ICE_SERVERS must be a JSON array with at most 8 entries.")

    parsed_servers = []
    for server in servers:
        if not isinstance(server, dict) or set(server) - {
            "urls",
            "username",
            "credential",
            "credentialType",
        }:
            raise ValueError("Each TATOU_ICE_SERVERS entry must contain ICE server fields only.")

        urls = server.get("urls")
        if isinstance(urls, str):
            urls = [urls]
        if (
            not isinstance(urls, list)
            or not urls
            or len(urls) > 8
            or any(not isinstance(url, str) or len(url) > 2048 for url in urls)
        ):
            raise ValueError("Each ICE server must have one or more valid urls.")

        has_turn_url = False
        for url in urls:
            try:
                parsed_url = urlsplit(url)
            except ValueError as error:
                raise ValueError("Each ICE server url must be a valid STUN or TURN url.") from error
            if (
                parsed_url.scheme.lower() not in {"stun", "stuns", "turn", "turns"}
                or not parsed_url.path
                or parsed_url.username
                or parsed_url.password
                or parsed_url.fragment
            ):
                raise ValueError("Each ICE server url must be a valid STUN or TURN url.")
            has_turn_url = has_turn_url or parsed_url.scheme.lower() in {"turn", "turns"}

        username = server.get("username")
        credential = server.get("credential")
        if (username is None) != (credential is None):
            raise ValueError("TURN username and credential must be provided together.")
        if has_turn_url and (
            not isinstance(username, str)
            or not username
            or not isinstance(credential, str)
            or not credential
        ):
            raise ValueError("TURN servers require a username and credential.")
        if not has_turn_url and (username is not None or credential is not None):
            raise ValueError("Credentials are only supported for TURN servers.")

        credential_type = server.get("credentialType", "password")
        if not isinstance(credential_type, str) or credential_type not in {"password", "oauth"}:
            raise ValueError("TURN credentialType must be 'password' or 'oauth'.")
        parsed_server: dict[str, Any] = {"urls": urls}
        if username is not None:
            parsed_server["username"] = username
            parsed_server["credential"] = credential
            parsed_server["credentialType"] = credential_type
        parsed_servers.append(parsed_server)
    return parsed_servers


def get_user_id(request: Request) -> str:
    user_id = request.session.get("user_id")
    if not user_id:
        raise HTTPException(status_code=401, detail="Connectez-vous pour continuer.")
    return str(user_id)


def ensure_same_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    if not origin:
        return
    expected = f"{request.url.scheme}://{request.url.netloc}"
    if origin.rstrip("/") != expected.rstrip("/"):
        raise HTTPException(status_code=403, detail="Origine de requête non autorisée.")


def create_app(
    database_path: str | Path | None = None,
    session_secret: str | None = None,
) -> FastAPI:
    db_path = Path(database_path or os.getenv("TATOU_DATABASE_PATH", ROOT / "data" / "tatou.sqlite3"))
    db_path.parent.mkdir(parents=True, exist_ok=True)
    share_base_url = os.getenv("TATOU_PUBLIC_BASE_URL", "").strip().rstrip("/")
    if share_base_url:
        parsed_share_url = urlsplit(share_base_url)
        if (
            parsed_share_url.scheme not in {"http", "https"}
            or not parsed_share_url.netloc
            or parsed_share_url.path not in {"", "/"}
            or parsed_share_url.query
            or parsed_share_url.fragment
            or parsed_share_url.username
            or parsed_share_url.password
        ):
            raise ValueError("TATOU_PUBLIC_BASE_URL must be an http(s) origin without credentials or a path.")
        if os.getenv("TATOU_ENV") == "production" and parsed_share_url.scheme != "https":
            raise ValueError("TATOU_PUBLIC_BASE_URL must use HTTPS in production.")
    configured_ice_servers = parse_ice_servers(os.getenv("TATOU_ICE_SERVERS", ""))
    secret = session_secret or os.getenv("TATOU_SESSION_SECRET")
    if not secret:
        secret = secrets.token_urlsafe(48)
        logger.warning(
            "TATOU_SESSION_SECRET is unset; sessions will be invalidated on restart. "
            "Set it before deployment."
        )
    hub = RoomHub()
    serializer = URLSafeSerializer(secret, salt="tatou-websocket-session")

    @contextmanager
    def connect_db():
        connection = sqlite3.connect(db_path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 10000")
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def init_db() -> None:
        with connect_db() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id TEXT PRIMARY KEY,
                    email TEXT NOT NULL UNIQUE,
                    name TEXT NOT NULL,
                    password_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS rooms (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    owner_id TEXT NOT NULL REFERENCES users(id),
                    visibility TEXT NOT NULL CHECK (visibility IN ('public', 'private')),
                    invite_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS room_members (
                    room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
                    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    joined_at TEXT NOT NULL,
                    PRIMARY KEY (room_id, user_id)
                );
                CREATE TABLE IF NOT EXISTS messages (
                    id TEXT PRIMARY KEY,
                    room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
                    user_id TEXT NOT NULL REFERENCES users(id),
                    user_name TEXT NOT NULL,
                    body TEXT NOT NULL CHECK (length(body) <= 1500),
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS room_media (
                    room_id TEXT PRIMARY KEY REFERENCES rooms(id) ON DELETE CASCADE,
                    media_url TEXT NOT NULL,
                    position REAL NOT NULL DEFAULT 0,
                    is_playing INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS messages_room_created
                    ON messages(room_id, created_at);
                """
            )

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        init_db()
        yield

    app = FastAPI(
        title="Tatou",
        description="Salons privés, chat temps réel et appels vidéo entre amis.",
        version="1.0.0",
        lifespan=lifespan,
    )
    app.add_middleware(
        SessionMiddleware,
        secret_key=secret,
        session_cookie="tatou_session",
        max_age=60 * 60 * 24 * 7,
        same_site="lax",
        https_only=os.getenv("TATOU_ENV") == "production",
    )
    app.mount("/static", StaticFiles(directory=ROOT / "web"), name="static")

    def user_payload(user: sqlite3.Row) -> dict[str, str]:
        return {"id": user["id"], "email": user["email"], "name": user["name"]}

    def set_realtime_cookie(response: Response, user_id: str) -> None:
        response.set_cookie(
            key="tatou_realtime",
            value=serializer.dumps({"user_id": user_id}),
            max_age=60 * 60 * 24 * 7,
            path="/",
            httponly=True,
            secure=os.getenv("TATOU_ENV") == "production",
            samesite="lax",
        )

    def room_payload(room: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": room["id"],
            "name": room["name"],
            "owner": room["owner_name"],
            "visibility": room["visibility"],
            "member_count": room["member_count"],
        }

    def require_membership(db: sqlite3.Connection, room_id: str, user_id: str) -> None:
        member = db.execute(
            "SELECT 1 FROM room_members WHERE room_id = ? AND user_id = ?",
            (room_id, user_id),
        ).fetchone()
        if not member:
            raise HTTPException(status_code=403, detail="Vous n’êtes pas membre de ce salon.")

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(ROOT / "web" / "index.html")

    @app.get("/api/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "app": "tatou"}

    @app.get("/api/config")
    def public_config() -> dict[str, str]:
        return {"share_base_url": share_base_url}

    @app.get("/api/ice-servers")
    def ice_server_config(request: Request, response: Response) -> dict[str, Any]:
        user_id = get_user_id(request)
        response.headers["Cache-Control"] = "no-store"
        with connect_db() as db:
            user = db.execute("SELECT 1 FROM users WHERE id = ?", (user_id,)).fetchone()
        if not user:
            request.session.clear()
            raise HTTPException(status_code=401, detail="Session expirée.")
        ice_servers = [{"urls": "stun:stun.l.google.com:19302"}, *configured_ice_servers]
        return {
            "ice_servers": ice_servers,
            "turn_available": any(
                urlsplit(url).scheme.lower() in {"turn", "turns"}
                for server in configured_ice_servers
                for url in server["urls"]
            ),
        }

    @app.get("/api/me")
    def me(request: Request) -> dict[str, Any]:
        user_id = get_user_id(request)
        with connect_db() as db:
            user = db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if not user:
            request.session.clear()
            raise HTTPException(status_code=401, detail="Session expirée.")
        return {"user": user_payload(user)}

    @app.post("/api/auth/register", status_code=201)
    def register(payload: Credentials, request: Request, response: Response) -> dict[str, Any]:
        ensure_same_origin(request)
        email = payload.email.strip().lower()
        if "@" not in email or email.startswith("@") or email.endswith("@"):
            raise HTTPException(status_code=422, detail="Adresse e-mail invalide.")
        user_id = str(uuid.uuid4())
        name = (payload.name or email.split("@", 1)[0]).strip()
        if not name:
            raise HTTPException(status_code=422, detail="Choisissez un nom d’affichage.")
        try:
            with connect_db() as db:
                db.execute(
                    "INSERT INTO users (id, email, name, password_hash, created_at) VALUES (?, ?, ?, ?, ?)",
                    (user_id, email, name, PASSWORD_HASHER.hash(payload.password), utc_now()),
                )
        except sqlite3.IntegrityError as error:
            raise HTTPException(status_code=409, detail="Cette adresse e-mail est déjà utilisée.") from error
        request.session.clear()
        request.session["user_id"] = user_id
        set_realtime_cookie(response, user_id)
        return {"user": {"id": user_id, "email": email, "name": name}}

    @app.post("/api/auth/login")
    def login(payload: Credentials, request: Request, response: Response) -> dict[str, Any]:
        ensure_same_origin(request)
        email = payload.email.strip().lower()
        with connect_db() as db:
            user = db.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        if not user or not PASSWORD_HASHER.verify(payload.password, user["password_hash"]):
            raise HTTPException(status_code=401, detail="E-mail ou mot de passe incorrect.")
        request.session.clear()
        request.session["user_id"] = user["id"]
        set_realtime_cookie(response, user["id"])
        return {"user": user_payload(user)}

    @app.post("/api/auth/logout")
    def logout(request: Request, response: Response) -> dict[str, bool]:
        ensure_same_origin(request)
        request.session.clear()
        response.delete_cookie("tatou_realtime", path="/", httponly=True, secure=os.getenv("TATOU_ENV") == "production", samesite="lax")
        return {"ok": True}

    @app.get("/api/rooms")
    def list_rooms(request: Request) -> dict[str, list[dict[str, Any]]]:
        user_id = get_user_id(request)
        with connect_db() as db:
            rows = db.execute(
                """
                SELECT r.id, r.name, r.visibility, u.name AS owner_name,
                       COUNT(DISTINCT m.user_id) AS member_count
                FROM rooms r
                JOIN users u ON u.id = r.owner_id
                LEFT JOIN room_members m ON m.room_id = r.id
                WHERE r.visibility = 'public'
                   OR EXISTS (
                       SELECT 1 FROM room_members mine
                       WHERE mine.room_id = r.id AND mine.user_id = ?
                   )
                GROUP BY r.id
                ORDER BY r.created_at DESC
                """,
                (user_id,),
            ).fetchall()
        return {"rooms": [room_payload(row) for row in rows]}

    @app.post("/api/rooms", status_code=201)
    def create_room(payload: NewRoom, request: Request) -> dict[str, Any]:
        ensure_same_origin(request)
        user_id = get_user_id(request)
        if payload.visibility not in {"public", "private"}:
            raise HTTPException(status_code=422, detail="Visibilité de salon invalide.")
        room_name = payload.name.strip()
        if len(room_name) < 2:
            raise HTTPException(status_code=422, detail="Le nom du salon doit contenir au moins 2 caractères.")
        room_id = str(uuid.uuid4())
        invite = secrets.token_urlsafe(24)
        with connect_db() as db:
            owner = db.execute("SELECT name FROM users WHERE id = ?", (user_id,)).fetchone()
            db.execute(
                """
                INSERT INTO rooms (id, name, owner_id, visibility, invite_hash, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (room_id, room_name, user_id, payload.visibility, make_invite_hash(invite), utc_now()),
            )
            db.execute(
                "INSERT INTO room_members (room_id, user_id, joined_at) VALUES (?, ?, ?)",
                (room_id, user_id, utc_now()),
            )
        return {
            "room": {
                "id": room_id,
                "name": room_name,
                "owner": owner["name"],
                "visibility": payload.visibility,
                "member_count": 1,
            },
            "invite": invite,
        }

    @app.post("/api/rooms/{room_id}/join")
    def join_room(room_id: str, payload: JoinRoom, request: Request) -> dict[str, Any]:
        ensure_same_origin(request)
        user_id = get_user_id(request)
        with connect_db() as db:
            room = db.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
            if not room:
                raise HTTPException(status_code=404, detail="Salon introuvable.")
            existing = db.execute(
                "SELECT 1 FROM room_members WHERE room_id = ? AND user_id = ?",
                (room_id, user_id),
            ).fetchone()
            if not existing:
                if room["visibility"] == "private":
                    supplied_hash = make_invite_hash(payload.invite or "")
                    if not hmac.compare_digest(supplied_hash, room["invite_hash"]):
                        raise HTTPException(status_code=403, detail="Lien d’invitation invalide.")
                db.execute(
                    "INSERT INTO room_members (room_id, user_id, joined_at) VALUES (?, ?, ?)",
                    (room_id, user_id, utc_now()),
                )
            result = db.execute(
                """
                SELECT r.id, r.name, r.visibility, u.name AS owner_name,
                       COUNT(DISTINCT m.user_id) AS member_count
                FROM rooms r JOIN users u ON u.id = r.owner_id
                LEFT JOIN room_members m ON m.room_id = r.id
                WHERE r.id = ? GROUP BY r.id
                """,
                (room_id,),
            ).fetchone()
        return {"room": room_payload(result)}

    @app.post("/api/rooms/{room_id}/invite")
    def regenerate_invite(room_id: str, request: Request) -> dict[str, str]:
        ensure_same_origin(request)
        user_id = get_user_id(request)
        invite = secrets.token_urlsafe(24)
        with connect_db() as db:
            room = db.execute(
                "SELECT owner_id, visibility FROM rooms WHERE id = ?",
                (room_id,),
            ).fetchone()
            if not room:
                raise HTTPException(status_code=404, detail="Salon introuvable.")
            if room["owner_id"] != user_id:
                raise HTTPException(status_code=403, detail="Seul le propriétaire peut créer un lien d’invitation.")
            if room["visibility"] != "private":
                raise HTTPException(status_code=422, detail="Ce salon public n’a pas besoin de lien privé.")
            db.execute(
                "UPDATE rooms SET invite_hash = ? WHERE id = ?",
                (make_invite_hash(invite), room_id),
            )
        return {"invite": invite}

    @app.get("/api/rooms/{room_id}/messages")
    def room_messages(room_id: str, request: Request) -> dict[str, list[dict[str, str]]]:
        user_id = get_user_id(request)
        with connect_db() as db:
            require_membership(db, room_id, user_id)
            rows = db.execute(
                """
                SELECT id, user_id, user_name, body, created_at
                FROM messages WHERE room_id = ?
                ORDER BY created_at DESC LIMIT 100
                """,
                (room_id,),
            ).fetchall()
        return {
            "messages": [
                {
                    "id": row["id"],
                    "user_id": row["user_id"],
                    "name": row["user_name"],
                    "body": row["body"],
                    "created_at": row["created_at"],
                }
                for row in reversed(rows)
            ]
        }

    def socket_identity(websocket: WebSocket) -> dict[str, Any] | None:
        cookie = websocket.cookies.get("tatou_realtime")
        if not cookie:
            return None
        try:
            return serializer.loads(cookie)
        except BadSignature:
            return None

    @app.websocket("/ws/rooms/{room_id}")
    async def room_socket(websocket: WebSocket, room_id: str) -> None:
        session = socket_identity(websocket)
        user_id = session.get("user_id") if isinstance(session, dict) else None
        if not user_id:
            await websocket.close(code=4401, reason="Authentification requise")
            return
        with connect_db() as db:
            user = db.execute("SELECT id, name FROM users WHERE id = ?", (user_id,)).fetchone()
            member = db.execute(
                "SELECT 1 FROM room_members WHERE room_id = ? AND user_id = ?",
                (room_id, user_id),
            ).fetchone()
            media = db.execute(
                "SELECT media_url, position, is_playing FROM room_media WHERE room_id = ?",
                (room_id,),
            ).fetchone()
        if not user or not member:
            await websocket.close(code=4403, reason="Accès au salon refusé")
            return

        await websocket.accept()
        peer = RoomSocket(websocket, user["id"], user["name"])
        roster = await hub.add(room_id, peer)
        await websocket.send_json({"type": "presence", "peers": roster})
        if media:
            await websocket.send_json(
                {
                    "type": "media_state",
                    "url": media["media_url"],
                    "position": media["position"],
                    "is_playing": bool(media["is_playing"]),
                }
            )
        await hub.broadcast(
            room_id,
            {"type": "peer_joined", "peer": {"id": peer.user_id, "name": peer.name}},
            exclude=websocket,
        )
        try:
            while True:
                raw = await websocket.receive_text()
                if len(raw) > 16_384:
                    await websocket.close(code=1009, reason="Message trop volumineux")
                    break
                try:
                    data = json.loads(raw)
                except json.JSONDecodeError:
                    await websocket.close(code=1003, reason="JSON invalide")
                    break
                if not isinstance(data, dict):
                    continue
                event_type = data.get("type")
                if event_type in {"chat", "link"}:
                    body = data.get("body") if event_type == "chat" else data.get("url")
                    if (
                        not isinstance(body, str)
                        or not body.strip()
                        or len(body) > 1500
                        or (event_type == "link" and not is_web_url(body))
                    ):
                        await websocket.send_json(
                            {"type": "error", "message": "Message ou lien invalide."}
                        )
                        continue
                    body = body.strip()
                    message_id, created_at = str(uuid.uuid4()), utc_now()
                    with connect_db() as db:
                        db.execute(
                            """
                            INSERT INTO messages (id, room_id, user_id, user_name, body, created_at)
                            VALUES (?, ?, ?, ?, ?, ?)
                            """,
                            (message_id, room_id, peer.user_id, peer.name, body, created_at),
                        )
                    await hub.broadcast(
                        room_id,
                        {
                            "type": "chat",
                            "message": {
                                "id": message_id,
                                "user_id": peer.user_id,
                                "name": peer.name,
                                "body": body,
                                "created_at": created_at,
                            },
                        },
                    )
                elif event_type == "reaction":
                    emoji = data.get("emoji")
                    if isinstance(emoji, str) and emoji in {
                        "👏",
                        "❤️",
                        "😂",
                        "🎉",
                        "👍",
                    }:
                        await hub.broadcast(
                            room_id,
                            {"type": "reaction", "emoji": emoji, "by": peer.name},
                        )
                    else:
                        await websocket.send_json(
                            {"type": "error", "message": "Réaction non autorisée."}
                        )
                elif event_type == "signal":
                    target = data.get("to")
                    signal = data.get("signal")
                    if (
                        isinstance(target, str)
                        and target != peer.user_id
                        and isinstance(signal, dict)
                        and len(json.dumps(signal)) <= 12_000
                    ):
                        await hub.send_to(
                            room_id,
                            target,
                            {
                                "type": "signal",
                                "from": {"id": peer.user_id, "name": peer.name},
                                "signal": signal,
                            },
                        )
                elif event_type == "media":
                    media_url = data.get("url")
                    if (
                        isinstance(media_url, str)
                        and len(media_url) <= 2048
                        and is_web_url(media_url)
                    ):
                        with connect_db() as db:
                            db.execute(
                                """
                                INSERT INTO room_media (room_id, media_url, position, is_playing, updated_at)
                                VALUES (?, ?, 0, 0, ?)
                                ON CONFLICT(room_id) DO UPDATE SET
                                    media_url = excluded.media_url,
                                    position = 0,
                                    is_playing = 0,
                                    updated_at = excluded.updated_at
                                """,
                                (room_id, media_url, utc_now()),
                            )
                        await hub.broadcast(
                            room_id,
                            {"type": "media", "url": media_url, "by": peer.name},
                            exclude=websocket,
                        )
                    else:
                        await websocket.send_json(
                            {
                                "type": "error",
                                "message": "Entre une adresse web HTTP ou HTTPS valide pour partager le contenu.",
                            }
                        )
                elif event_type == "playback":
                    action = data.get("action")
                    position = data.get("position", 0)
                    if (
                        action in {"play", "pause"}
                        and isinstance(position, (int, float))
                        and 0 <= position <= 86_400
                    ):
                        with connect_db() as db:
                            db.execute(
                                """
                                UPDATE room_media SET position = ?, is_playing = ?, updated_at = ?
                                WHERE room_id = ?
                                """,
                                (position, int(action == "play"), utc_now(), room_id),
                            )
                        await hub.broadcast(
                            room_id,
                            {
                                "type": "playback",
                                "action": action,
                                "position": position,
                                "by": peer.name,
                            },
                            exclude=websocket,
                        )
                elif event_type == "playback_sync":
                    position = data.get("position")
                    if isinstance(position, (int, float)) and 0 <= position <= 86_400:
                        with connect_db() as db:
                            db.execute(
                                """
                                UPDATE room_media SET position = ?, updated_at = ?
                                WHERE room_id = ? AND is_playing = 1
                                """,
                                (position, utc_now(), room_id),
                            )
        except WebSocketDisconnect:
            pass
        finally:
            remaining = await hub.remove(room_id, peer)
            await hub.broadcast(
                room_id,
                {
                    "type": "peer_left",
                    "peer": {"id": peer.user_id, "name": peer.name},
                    "peers": remaining,
                },
            )

    return app


app = create_app()
