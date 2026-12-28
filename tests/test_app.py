import json

import pytest
from fastapi.testclient import TestClient

from app.main import create_app, youtube_video_id


@pytest.fixture
def app(tmp_path):
    return create_app(tmp_path / "tatou-test.sqlite3", "test-session-secret")


def register(client: TestClient, email: str, name: str):
    response = client.post(
        "/api/auth/register",
        json={"email": email, "name": name, "password": "test-password-123"},
    )
    assert response.status_code == 201, response.text
    return response.json()["user"]


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://www.youtube.com/watch?v=n8KPhLC42UY&list=PL123", "n8KPhLC42UY"),
        ("https://youtu.be/n8KPhLC42UY?t=32", "n8KPhLC42UY"),
        ("https://www.youtube.com/shorts/n8KPhLC42UY", "n8KPhLC42UY"),
        ("https://youtube.com.example.org/watch?v=n8KPhLC42UY", None),
        ("https://www.youtube.com/watch?v=too-short", None),
    ],
)
def test_youtube_video_id(url, expected):
    assert youtube_video_id(url) == expected


def test_account_cookie_and_duplicate_email(app):
    with TestClient(app) as client:
        response = client.post(
            "/api/auth/register",
            json={"email": " Camille@EXAMPLE.com ", "name": "Camille", "password": "test-password-123"},
        )
        assert response.status_code == 201
        assert "httponly" in response.headers["set-cookie"].lower()
        assert client.get("/api/me").json()["user"]["email"] == "camille@example.com"

        duplicate = client.post(
            "/api/auth/register",
            json={"email": "camille@example.com", "name": "Cam", "password": "test-password-123"},
        )
        assert duplicate.status_code == 409

        bad_login = client.post(
            "/api/auth/login",
            json={"email": "camille@example.com", "password": "wrong-password"},
        )
        assert bad_login.status_code == 401

        logout = client.post("/api/auth/logout")
        assert logout.status_code == 200
        assert client.get("/api/me").status_code == 401


def test_room_visibility_membership_and_invites(app):
    with TestClient(app) as owner, TestClient(app) as guest:
        register(owner, "owner@example.com", "Camille")
        register(guest, "guest@example.com", "Noé")

        public = owner.post("/api/rooms", json={"name": "Soirée jeux", "visibility": "public"})
        assert public.status_code == 201
        public_room = public.json()["room"]
        assert public_room["member_count"] == 1
        assert guest.get("/api/rooms").json()["rooms"][0]["id"] == public_room["id"]
        assert guest.get(f"/api/rooms/{public_room['id']}/messages").status_code == 403
        assert guest.post(f"/api/rooms/{public_room['id']}/join", json={}).status_code == 200

        private = owner.post("/api/rooms", json={"name": "Les proches", "visibility": "private"})
        private_room = private.json()["room"]
        invite = private.json()["invite"]
        assert private_room["id"] not in {
            room["id"] for room in guest.get("/api/rooms").json()["rooms"]
        }
        assert guest.post(f"/api/rooms/{private_room['id']}/join", json={}).status_code == 403
        assert guest.post(
            f"/api/rooms/{private_room['id']}/join", json={"invite": invite}
        ).status_code == 200
        renewed = owner.post(f"/api/rooms/{private_room['id']}/invite")
        assert renewed.status_code == 200
        assert renewed.json()["invite"] != invite
        assert guest.post(
            f"/api/rooms/{private_room['id']}/join", json={"invite": invite}
        ).status_code == 200

        new_guest = TestClient(app)
        register(new_guest, "another@example.com", "Sam")
        assert new_guest.post(
            f"/api/rooms/{private_room['id']}/join", json={"invite": invite}
        ).status_code == 403
        assert new_guest.post(
            f"/api/rooms/{private_room['id']}/join", json={"invite": renewed.json()["invite"]}
        ).status_code == 200
        new_guest.close()


def test_room_chat_is_persisted_and_broadcast(app):
    with TestClient(app) as owner, TestClient(app) as guest_setup:
        owner_user = register(owner, "owner@example.com", "Camille")
        register(guest_setup, "guest@example.com", "Noé")
        room = owner.post("/api/rooms", json={"name": "Discussion"}).json()["room"]
        guest_setup.post(f"/api/rooms/{room['id']}/join", json={})
        guest_token = guest_setup.cookies.get("tatou_realtime")

        with owner.websocket_connect(f"/ws/rooms/{room['id']}") as owner_socket:
            assert owner_socket.receive_json()["type"] == "presence"
            with owner.websocket_connect(
                f"/ws/rooms/{room['id']}",
                headers={"Cookie": f"tatou_realtime={guest_token}"},
            ) as guest_socket:
                assert guest_socket.receive_json()["type"] == "presence"
                assert owner_socket.receive_json()["type"] == "peer_joined"
                guest_socket.send_text(json.dumps({"type": "chat", "body": "Bonjour la bande !"}))

                owner_message = owner_socket.receive_json()
                guest_message = guest_socket.receive_json()
                assert owner_message == guest_message
                assert owner_message["message"]["body"] == "Bonjour la bande !"
                assert owner_message["message"]["name"] == "Noé"
                guest_socket.send_json({"type": "reaction", "emoji": "👏"})
                reaction_for_owner = owner_socket.receive_json()
                reaction_for_guest = guest_socket.receive_json()
                assert reaction_for_owner == reaction_for_guest == {
                    "type": "reaction",
                    "emoji": "👏",
                    "by": "Noé",
                }
                guest_socket.send_json({"type": "reaction", "emoji": ["👏"]})
                assert guest_socket.receive_json() == {
                    "type": "error",
                    "message": "Réaction non autorisée.",
                }
                guest_socket.send_json(
                    {"type": "link", "url": "https://example.org/watch?id=123"}
                )
                link_for_owner = owner_socket.receive_json()
                link_for_guest = guest_socket.receive_json()
                assert link_for_owner == link_for_guest
                assert link_for_owner["type"] == "chat"
                assert link_for_owner["message"]["body"] == "https://example.org/watch?id=123"
                guest_socket.send_json({"type": "link", "url": "javascript:alert(1)"})
                assert guest_socket.receive_json() == {
                    "type": "error",
                    "message": "Message ou lien invalide.",
                }
                guest_socket.send_json(
                    {"type": "media", "url": "javascript:alert(1)"}
                )
                media_error = guest_socket.receive_json()
                assert media_error["type"] == "error"
                assert "HTTP ou HTTPS" in media_error["message"]
                guest_socket.send_json(
                    {
                        "type": "signal",
                        "to": owner_user["id"],
                        "signal": {"description": {"type": "offer", "sdp": "offer-data"}},
                    }
                )
                signal = owner_socket.receive_json()
                assert signal["type"] == "signal"
                assert signal["from"]["name"] == "Noé"
                assert signal["signal"]["description"]["type"] == "offer"
                guest_socket.send_json(
                    {"type": "media", "url": "https://media.example/video.mp4"}
                )
                assert owner_socket.receive_json()["type"] == "media"
                guest_socket.send_json(
                    {"type": "playback", "action": "play", "position": 12.5}
                )
                playback = owner_socket.receive_json()
                assert playback["position"] == 12.5
                assert playback["action"] == "play"
                guest_socket.send_json({"type": "playback_sync", "position": 17.25})

        history = owner.get(f"/api/rooms/{room['id']}/messages").json()["messages"]
        assert [message["body"] for message in history] == [
            "Bonjour la bande !",
            "https://example.org/watch?id=123",
        ]
        with owner.websocket_connect(f"/ws/rooms/{room['id']}") as reconnect:
            assert reconnect.receive_json()["type"] == "presence"
            media_state = reconnect.receive_json()
            assert media_state == {
                "type": "media_state",
                "url": "https://media.example/video.mp4",
                "position": 17.25,
                "is_playing": True,
            }


def test_youtube_media_is_broadcast_and_persisted(app):
    with TestClient(app) as owner, TestClient(app) as guest:
        register(owner, "youtube-owner@example.com", "Camille")
        register(guest, "youtube-guest@example.com", "Noé")
        room = owner.post("/api/rooms", json={"name": "YouTube"}).json()["room"]
        guest.post(f"/api/rooms/{room['id']}/join", json={})
        guest_token = guest.cookies.get("tatou_realtime")
        youtube_url = "https://www.youtube.com/watch?v=n8KPhLC42UY&list=PL123"

        with owner.websocket_connect(f"/ws/rooms/{room['id']}") as owner_socket:
            assert owner_socket.receive_json()["type"] == "presence"
            with owner.websocket_connect(
                f"/ws/rooms/{room['id']}",
                headers={"Cookie": f"tatou_realtime={guest_token}"},
            ) as guest_socket:
                assert guest_socket.receive_json()["type"] == "presence"
                assert owner_socket.receive_json()["type"] == "peer_joined"
                guest_socket.send_json({"type": "media", "url": youtube_url})
                assert owner_socket.receive_json() == {
                    "type": "media",
                    "url": youtube_url,
                    "by": "Noé",
                }

        with owner.websocket_connect(f"/ws/rooms/{room['id']}") as reconnect:
            assert reconnect.receive_json()["type"] == "presence"
            assert reconnect.receive_json() == {
                "type": "media_state",
                "url": youtube_url,
                "position": 0,
                "is_playing": False,
            }


def test_web_page_is_broadcast_as_shared_media(app):
    with TestClient(app) as owner, TestClient(app) as guest:
        register(owner, "page-owner@example.com", "Camille")
        register(guest, "page-guest@example.com", "Noé")
        room = owner.post("/api/rooms", json={"name": "Page web"}).json()["room"]
        guest.post(f"/api/rooms/{room['id']}/join", json={})
        guest_token = guest.cookies.get("tatou_realtime")
        page_url = "https://example.org/article?id=123"

        with owner.websocket_connect(f"/ws/rooms/{room['id']}") as owner_socket:
            assert owner_socket.receive_json()["type"] == "presence"
            with owner.websocket_connect(
                f"/ws/rooms/{room['id']}",
                headers={"Cookie": f"tatou_realtime={guest_token}"},
            ) as guest_socket:
                assert guest_socket.receive_json()["type"] == "presence"
                assert owner_socket.receive_json()["type"] == "peer_joined"
                guest_socket.send_json({"type": "media", "url": page_url})
                assert owner_socket.receive_json() == {
                    "type": "media",
                    "url": page_url,
                    "by": "Noé",
                }


def test_cross_origin_mutation_is_rejected(app):
    with TestClient(app) as client:
        register(client, "owner@example.com", "Camille")
        response = client.post(
            "/api/rooms",
            headers={"Origin": "https://example.org"},
            json={"name": "Pas depuis ailleurs"},
        )
        assert response.status_code == 403


def test_health_endpoint(app):
    with TestClient(app) as client:
        assert client.get("/api/health").json() == {"status": "ok", "app": "tatou"}
        assert client.get("/api/config").json() == {"share_base_url": ""}

def test_public_share_origin_configuration(tmp_path, monkeypatch):
    monkeypatch.setenv("TATOU_PUBLIC_BASE_URL", "https://tatou.example.com/")
    configured_app = create_app(tmp_path / "public.sqlite3", "test-session-secret")
    with TestClient(configured_app) as client:
        assert client.get("/api/config").json() == {
            "share_base_url": "https://tatou.example.com"
        }


def test_ice_server_config_requires_authentication(app):
    with TestClient(app) as client:
        assert client.get("/api/ice-servers").status_code == 401


def test_ice_server_config_defaults_to_stun_without_turn(tmp_path, monkeypatch):
    monkeypatch.delenv("TATOU_ICE_SERVERS", raising=False)
    configured_app = create_app(tmp_path / "default-ice-servers.sqlite3", "test-session-secret")
    with TestClient(configured_app) as client:
        register(client, "stun-user@example.com", "Noé")
        response = client.get("/api/ice-servers")
        assert response.json() == {
            "ice_servers": [{"urls": "stun:stun.l.google.com:19302"}],
            "turn_available": False,
        }


def test_ice_server_config_includes_turn_credentials_for_signed_in_users(
    tmp_path, monkeypatch
):
    monkeypatch.setenv(
        "TATOU_ICE_SERVERS",
        json.dumps(
            [
                {
                    "urls": [
                        "turn:turn.example.com:3478?transport=udp",
                        "turns:turn.example.com:5349?transport=tcp",
                    ],
                    "username": "turn-user",
                    "credential": "turn-credential",
                }
            ]
        ),
    )
    configured_app = create_app(tmp_path / "ice-servers.sqlite3", "test-session-secret")
    with TestClient(configured_app) as client:
        register(client, "ice-user@example.com", "Camille")
        response = client.get("/api/ice-servers")
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert response.json() == {
            "ice_servers": [
                {"urls": "stun:stun.l.google.com:19302"},
                {
                    "urls": [
                        "turn:turn.example.com:3478?transport=udp",
                        "turns:turn.example.com:5349?transport=tcp",
                    ],
                    "username": "turn-user",
                    "credential": "turn-credential",
                    "credentialType": "password",
                },
            ],
            "turn_available": True,
        }


def test_invalid_turn_server_configuration_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setenv(
        "TATOU_ICE_SERVERS",
        json.dumps([{"urls": "turn:turn.example.com:3478"}]),
    )
    with pytest.raises(ValueError, match="TURN servers require"):
        create_app(tmp_path / "invalid-ice-servers.sqlite3", "test-session-secret")


def test_invalid_public_share_origin_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setenv("TATOU_PUBLIC_BASE_URL", "javascript:alert(1)")
    with pytest.raises(ValueError, match="TATOU_PUBLIC_BASE_URL"):
        create_app(tmp_path / "invalid.sqlite3", "test-session-secret")


def test_unauthenticated_socket_is_rejected(app):
    from starlette.websockets import WebSocketDisconnect

    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/ws/rooms/not-a-room"):
                pass
