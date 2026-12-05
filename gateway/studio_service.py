"""Authenticated voice sessions and the Jetson's task inbox."""
import asyncio
import getpass
import json
import os
import sqlite3
import time
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

GATEWAY = Path(__file__).resolve().parent
VOICE_CONFIG = GATEWAY / "voice.json"
TASK_DB = GATEWAY / "tasks.sqlite3"
STATIC = {
    "/studio/": ("index.html", "text/html; charset=utf-8"),
    "/studio/studio.css": ("studio.css", "text/css; charset=utf-8"),
    "/studio/studio.js": ("studio.js", "text/javascript; charset=utf-8"),
}
JSON_TYPE = "application/json; charset=utf-8"


def configure_voice():
    agent_id = input("ElevenLabs Agent-ID: ").strip()
    if not agent_id:
        raise SystemExit("Die Agent-ID ist erforderlich.")
    mode = input("Agent-Zugang [private/public, Standard private]: ").strip().lower() or "private"
    if mode == "public":
        write_voice_config(agent_id)
    elif mode == "private":
        api_key = getpass.getpass("ElevenLabs API-Schlüssel: ").strip()
        if not api_key:
            raise SystemExit("Für private Agenten ist ein API-Schlüssel erforderlich.")
        write_voice_config(agent_id, api_key)
    else:
        raise SystemExit("Gültige Optionen sind private und public.")


def write_voice_config(agent_id, api_key=None):
    config = {"agent_id": agent_id}
    if api_key:
        config["api_key"] = api_key
    else:
        config["mode"] = "public"
    temporary = VOICE_CONFIG.with_suffix(".tmp")
    fd = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as stream:
        os.fchmod(stream.fileno(), 0o600)
        json.dump(config, stream)
    temporary.replace(VOICE_CONFIG)


def voice_config():
    try:
        config = json.loads(VOICE_CONFIG.read_text(encoding="utf-8"))
        if config.get("agent_id") and (config.get("mode") == "public" or config.get("api_key")):
            return config
    except (OSError, ValueError, AttributeError):
        return None


def signed_url(config):
    query = urlencode({"agent_id": config["agent_id"]})
    request = Request(
        "https://api.elevenlabs.io/v1/convai/conversation/get-signed-url?" + query,
        headers={"xi-api-key": config["api_key"], "Accept": "application/json"},
    )
    with urlopen(request, timeout=8) as response:
        return json.load(response)["signed_url"]


def tasks(description=None, source=None):
    connection = sqlite3.connect(str(TASK_DB))
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS task (
                    id INTEGER PRIMARY KEY,
                    description TEXT NOT NULL,
                    source TEXT NOT NULL,
                    recorded_at INTEGER NOT NULL
                )
            """)
            if description is not None:
                cursor = connection.execute(
                    "INSERT INTO task (description, source, recorded_at) VALUES (?, ?, ?)",
                    (description, source, int(time.time())),
                )
                return dict(connection.execute(
                    "SELECT * FROM task WHERE id = ?", (cursor.lastrowid,)
                ).fetchone())
            return [dict(row) for row in connection.execute(
                "SELECT * FROM task ORDER BY id DESC LIMIT 50"
            )]
    finally:
        connection.close()


async def handle(path, method, headers, reader, writer, respond, get_header, voice_slots):
    async def reply(status, payload):
        await respond(writer, status, json.dumps(payload, ensure_ascii=False), JSON_TYPE)

    if path == "/studio" and method == "GET":
        return await respond(writer, "302 Found", extra=[("Location", "/studio/")])
    if path in STATIC and method == "GET":
        filename, media_type = STATIC[path]
        return await respond(writer, "200 OK", (GATEWAY / "studio" / filename).read_bytes(), media_type,
                             extra=[("X-Content-Type-Options", "nosniff")])

    if method == "GET":
        if path == "/studio/api/status":
            return await reply("200 OK", {"voice_configured": bool(voice_config())})
        if path == "/studio/api/tasks":
            try:
                return await reply("200 OK", {"tasks": tasks()})
            except sqlite3.Error:
                return await reply("503 Service Unavailable", {"error": "Aufgaben sind gerade nicht verfügbar."})

    if method != "POST" or path not in ("/studio/api/session", "/studio/api/tasks"):
        return await reply("404 Not Found", {"error": "Diese Adresse gibt es nicht."})

    origin = urlsplit(get_header(headers, "Origin") or "")
    host = get_header(headers, "Host")
    fetch_site = get_header(headers, "Sec-Fetch-Site")
    if (origin.scheme not in ("https", "http") or origin.netloc != host
            or fetch_site not in (None, "same-origin")):
        return await reply("403 Forbidden", {"error": "Anfrage aus einer anderen Oberfläche."})
    content_type = (get_header(headers, "Content-Type") or "").split(";")[0].strip().lower()
    if content_type != "application/json" or get_header(headers, "Transfer-Encoding"):
        return await reply("415 Unsupported Media Type", {"error": "JSON erforderlich."})
    try:
        length = int(get_header(headers, "Content-Length") or 0)
        if not 0 < length <= 4096:
            raise ValueError()
        payload = json.loads(await asyncio.wait_for(reader.readexactly(length), 5))
        if not isinstance(payload, dict):
            raise ValueError()
    except (ValueError, asyncio.TimeoutError):
        return await reply("400 Bad Request", {"error": "Ungültige Anfrage."})

    if path == "/studio/api/session":
        config = voice_config()
        if not config:
            return await reply("503 Service Unavailable", {"error": "ElevenLabs ist noch nicht eingerichtet."})
        if config.get("mode") == "public":
            return await reply("200 OK", {"agent_id": config["agent_id"]})
        if voice_slots.locked():
            return await reply("429 Too Many Requests", {"error": "Bitte versuche es gleich noch einmal."})
        try:
            async with voice_slots:
                url = await asyncio.get_event_loop().run_in_executor(None, signed_url, config)
        except (URLError, OSError, ValueError, KeyError, TypeError):
            return await reply("502 Bad Gateway", {"error": "ElevenLabs konnte kein Gespräch starten. Agent-ID und Schlüssel prüfen."})
        return await reply("200 OK", {"signed_url": url})

    description = payload.get("description")
    source = payload.get("source")
    if (not isinstance(description, str) or not 1 <= len(description.strip()) <= 500
            or source not in ("voice", "manual")):
        return await reply("400 Bad Request", {"error": "Die Aufgabe braucht eine Beschreibung mit maximal 500 Zeichen."})
    try:
        task = tasks(description.strip(), source)
    except sqlite3.Error:
        return await reply("503 Service Unavailable", {"error": "Aufgabe konnte nicht gespeichert werden."})
    return await reply("201 Created", {"task": task})
