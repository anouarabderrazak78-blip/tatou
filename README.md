# Tatou

Tatou is a small, self-hostable social hangout app: accounts, public and
invitation-only rooms, persistent room chat, media sharing, synchronized
play/pause, peer-to-peer audio/video calls, draggable and resizable camera
tiles, live reactions, and cinema/gallery room layouts.

Screen sharing and background segmentation are not included.

Tatou attempts to display any HTTP(S) link in a sandboxed room frame and posts
the link in chat as a fallback. Some sites block embedding, in which case
members can open the chat link in a new tab. YouTube videos and direct
`.mp4`/`.webm` files also support synchronized playback controls.

## Run locally

Requires Python 3.12 or newer.

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
$env:TATOU_SESSION_SECRET = (python -c "import secrets; print(secrets.token_urlsafe(48))")
python -m uvicorn app.main:app --reload
```

Open <http://127.0.0.1:8000>. SQLite data is stored in `data/tatou.sqlite3`.
Override the location with `TATOU_DATABASE_PATH`.

## Host it on the Internet

The invite links must point at a server reachable by your guests; a
`127.0.0.1` link only points back to your own computer. The Docker setup keeps
SQLite data in a persistent volume and accepts the public URL as configuration.

### Render free demo

The included `render.yaml` defines a free web service and generates a session
secret. Put this project in a Git repository you control, connect that
repository to Render as a Blueprint, and set `TATOU_PUBLIC_BASE_URL` to the
exact HTTPS URL Render assigns to the service.

Render's free service sleeps after inactivity and its filesystem is ephemeral.
SQLite accounts, rooms, and chat history can be erased when it sleeps or
redeploys. This option is only suitable for a disposable demo, not real users.
Render requires a paid service for persistent disks.

For calls between restrictive networks, configure `TATOU_ICE_SERVERS` in
Render's environment settings with the JSON ICE server configuration from a
TURN provider. Use credentials intended for browser clients, not an account
password or provider API secret. The setting takes effect after Render
redeploys.

### Docker on a server

1. Use a server with Docker Compose and a domain whose DNS points to that server.
2. Copy `.env.example` to `.env`. Set `TATOU_PUBLIC_BASE_URL` to your HTTPS
   domain and replace `TATOU_SESSION_SECRET` with a freshly generated random
   value. Do not publish `.env`.
3. Run `docker compose up --build -d`.
4. Configure an HTTPS reverse proxy for `127.0.0.1:8000` with WebSocket support.
   Expose HTTPS publicly; keep port 8000 private.

The share dialog will then make links using `TATOU_PUBLIC_BASE_URL`.

## Run tests

```powershell
python -m pip install -r requirements-dev.txt
python -m pytest
```

## Deployment notes

- Set a stable, private `TATOU_SESSION_SECRET` and `TATOU_ENV=production`.
- Put the app behind HTTPS. Production cookies are marked `Secure`.
- Set `TATOU_PUBLIC_BASE_URL` to the public HTTPS address where the app is
  actually hosted; invitation links use this value. A localhost/127.0.0.1 link
  only works on the computer running the app.
- Keep the SQLite file on persistent storage and back it up.
- WebRTC uses a public STUN server for initial connectivity. For calls that
  cross restrictive networks, set `TATOU_ICE_SERVERS` to a JSON array containing
  TURN URLs and the provider-issued username and credential, for example:
  `[{"urls":["turn:turn.example.com:3478?transport=udp","turns:turn.example.com:5349?transport=tcp"],"username":"provider-user","credential":"provider-credential"}]`.
  Tatou returns this configuration only to signed-in users. Use credentials
  intended for browser clients; do not use provider account passwords or API
  secrets.
- Login is email/password. Google sign-in, email delivery/verification, password
  recovery, and abuse/rate-limit controls need provider credentials and a
  deployment-specific configuration; they are intentionally not faked.
- Media sharing accepts direct HTTP(S) video files such as MP4/WebM. Arbitrary
  streaming platforms may prohibit embedding or synchronized playback.
- For multiple application workers, use a shared realtime broker and a database
  intended for concurrent multi-instance writes instead of process-local
  WebSocket rooms and SQLite.
