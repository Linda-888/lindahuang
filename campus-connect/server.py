#!/usr/bin/env python3
"""Small, dependency-free API for the campus activity matching prototype.

Run with ``python3 server.py --port 8766`` from this directory. The SQLite
database lives in ``data/campus.db`` unless ``--db`` supplies another path.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import sqlite3
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit


ROOT = Path(__file__).resolve().parent
SESSION_NAME = "campus_session"
SESSION_SECONDS = 14 * 24 * 60 * 60
SECURE_SESSION_COOKIE = os.environ.get("CAMPUS_SECURE_COOKIE") == "1"
REQUIRE_EMAIL_VERIFICATION = os.environ.get("CAMPUS_REQUIRE_EMAIL_VERIFICATION") == "1"
RESEND_API_KEY = os.environ.get("CAMPUS_RESEND_API_KEY", "")
FROM_EMAIL = os.environ.get("CAMPUS_FROM_EMAIL", "")
VERIFICATION_OUTBOX = os.environ.get("CAMPUS_VERIFICATION_OUTBOX", "")
VERIFICATION_COOKIE_NAME = "campus_verify"
VERIFICATION_CODE_SECONDS = 10 * 60
VERIFICATION_CHALLENGE_SECONDS = 30 * 60
VERIFICATION_SEND_COOLDOWN = 60
VERIFICATION_SEND_WINDOW = 60 * 60
VERIFICATION_MAX_SENDS = 3
VERIFICATION_MAX_ATTEMPTS = 5
REAL_EMAIL_RE = re.compile(r"^[^\s@<>]+@(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,63}$")
MAX_JSON_BYTES = 32 * 1024
DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
DAY_INDEX = {day: index for index, day in enumerate(DAYS)}
TIME_RE = re.compile(r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
STATIC_SUFFIXES = {".html", ".css", ".js", ".json", ".svg", ".png", ".jpg", ".jpeg", ".webp", ".ico"}


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


@contextmanager
def database(path: Path):
    connection = sqlite3.connect(path, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 5000")
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def init_db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with database(path) as db:
        db.execute("PRAGMA journal_mode = WAL")
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                email TEXT NOT NULL UNIQUE,
                email_verified_at TEXT,
                password_hash TEXT NOT NULL,
                hobbies_json TEXT NOT NULL DEFAULT '[]',
                activities_json TEXT NOT NULL DEFAULT '[]',
                availability_json TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                expires_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS sessions_user_idx ON sessions(user_id);
            CREATE TABLE IF NOT EXISTS email_verifications (
                user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                code_hash TEXT NOT NULL,
                code_expires_at INTEGER NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                last_sent_at INTEGER NOT NULL,
                window_started_at INTEGER NOT NULL,
                sends_in_window INTEGER NOT NULL,
                challenge_hash TEXT NOT NULL,
                challenge_expires_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS invitations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                from_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                to_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                activity TEXT NOT NULL,
                day TEXT NOT NULL,
                start TEXT NOT NULL,
                end TEXT NOT NULL,
                message TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'accepted', 'declined')),
                created_at TEXT NOT NULL,
                responded_at TEXT,
                CHECK (from_user_id <> to_user_id)
            );
            CREATE INDEX IF NOT EXISTS invitations_to_idx ON invitations(to_user_id, id DESC);
            CREATE INDEX IF NOT EXISTS invitations_from_idx ON invitations(from_user_id, id DESC);
            CREATE TABLE IF NOT EXISTS conversations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                invitation_id INTEGER NOT NULL UNIQUE REFERENCES invitations(id) ON DELETE CASCADE,
                user_a_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                user_b_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL,
                CHECK (user_a_id <> user_b_id)
            );
            CREATE INDEX IF NOT EXISTS conversations_a_idx ON conversations(user_a_id);
            CREATE INDEX IF NOT EXISTS conversations_b_idx ON conversations(user_b_id);
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                sender_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                body TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS messages_conversation_idx
                ON messages(conversation_id, id DESC);
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                code TEXT NOT NULL UNIQUE,
                creator_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS event_attendees (
                event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                joined_at TEXT NOT NULL,
                PRIMARY KEY (event_id, user_id)
            );
            CREATE INDEX IF NOT EXISTS event_attendees_user_idx ON event_attendees(user_id);
            CREATE TABLE IF NOT EXISTS event_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
                sender_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                body TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS event_messages_event_idx
                ON event_messages(event_id, id DESC);
            CREATE TABLE IF NOT EXISTS meet_selections (
                event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
                from_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                to_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL,
                PRIMARY KEY (event_id, from_user_id, to_user_id),
                CHECK (from_user_id <> to_user_id)
            );
            CREATE TABLE IF NOT EXISTS meet_conversations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
                user_a_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                user_b_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL,
                UNIQUE (event_id, user_a_id, user_b_id),
                CHECK (user_a_id < user_b_id)
            );
            CREATE INDEX IF NOT EXISTS meet_conversations_a_idx ON meet_conversations(user_a_id);
            CREATE INDEX IF NOT EXISTS meet_conversations_b_idx ON meet_conversations(user_b_id);
            CREATE TABLE IF NOT EXISTS meet_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id INTEGER NOT NULL REFERENCES meet_conversations(id) ON DELETE CASCADE,
                sender_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                body TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS meet_messages_conversation_idx
                ON meet_messages(conversation_id, id DESC);
            CREATE TABLE IF NOT EXISTS followup_plans (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id INTEGER REFERENCES conversations(id) ON DELETE CASCADE,
                meet_conversation_id INTEGER REFERENCES meet_conversations(id) ON DELETE CASCADE,
                from_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                to_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                activity TEXT NOT NULL,
                activity_key TEXT NOT NULL,
                day TEXT NOT NULL,
                start TEXT NOT NULL,
                end TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'accepted', 'declined')),
                created_at TEXT NOT NULL,
                responded_at TEXT,
                CHECK (from_user_id <> to_user_id),
                CHECK (
                    (conversation_id IS NOT NULL AND meet_conversation_id IS NULL) OR
                    (conversation_id IS NULL AND meet_conversation_id IS NOT NULL)
                )
            );
            CREATE INDEX IF NOT EXISTS followup_plans_to_idx
                ON followup_plans(to_user_id, status);
            CREATE INDEX IF NOT EXISTS followup_plans_conversation_idx
                ON followup_plans(conversation_id, id DESC);
            CREATE INDEX IF NOT EXISTS followup_plans_meet_idx
                ON followup_plans(meet_conversation_id, id DESC);
            CREATE UNIQUE INDEX IF NOT EXISTS followup_pending_conversation_unique
                ON followup_plans(conversation_id, activity_key, day, start, end)
                WHERE status = 'pending' AND conversation_id IS NOT NULL;
            CREATE UNIQUE INDEX IF NOT EXISTS followup_pending_meet_unique
                ON followup_plans(meet_conversation_id, activity_key, day, start, end)
                WHERE status = 'pending' AND meet_conversation_id IS NOT NULL;
            """
        )
        columns = {row["name"] for row in db.execute("PRAGMA table_info(users)")}
        if "email_verified_at" not in columns:
            db.execute("ALTER TABLE users ADD COLUMN email_verified_at TEXT")


def check_verification_configuration(host: str) -> None:
    if not REQUIRE_EMAIL_VERIFICATION:
        return
    if VERIFICATION_OUTBOX:
        if SECURE_SESSION_COOKIE or host not in {"127.0.0.1", "localhost", "::1"}:
            raise RuntimeError("Verification outbox is only available on a local, non-HTTPS test server.")
        if RESEND_API_KEY or FROM_EMAIL:
            raise RuntimeError("Choose either the local verification outbox or the Resend sender.")
        outbox = Path(VERIFICATION_OUTBOX)
        if not outbox.is_absolute() or not outbox.parent.is_dir():
            raise RuntimeError("CAMPUS_VERIFICATION_OUTBOX must be an absolute path in an existing directory.")
        return
    if not RESEND_API_KEY or not FROM_EMAIL:
        raise RuntimeError("Email verification requires CAMPUS_RESEND_API_KEY and CAMPUS_FROM_EMAIL.")
    if host not in {"127.0.0.1", "localhost", "::1"} and not SECURE_SESSION_COOKIE:
        raise RuntimeError("Public email verification requires secure session cookies.")


def send_verification_code(email: str, code: str) -> None:
    if VERIFICATION_OUTBOX:
        line = json.dumps({"to": email, "code": code, "sent_at": now_iso()}, ensure_ascii=False) + "\n"
        try:
            fd = os.open(VERIFICATION_OUTBOX, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as outbox:
                outbox.write(line)
            return
        except OSError:
            raise ApiError(503, "Verification email could not be sent. Please try again.")
    payload = json.dumps({
        "from": FROM_EMAIL,
        "to": [email],
        "subject": "Your Campus Connect verification code",
        "text": f"Your Campus Connect verification code is {code}. It expires in 10 minutes.",
    }).encode("utf-8")
    request = urllib.request.Request(
        "https://api.resend.com/emails",
        data=payload,
        headers={"Authorization": f"Bearer {RESEND_API_KEY}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            if response.status < 200 or response.status >= 300:
                raise ApiError(503, "Verification email could not be sent. Please try again.")
    except (urllib.error.URLError, TimeoutError, OSError):
        raise ApiError(503, "Verification email could not be sent. Please try again.")


def password_hash(password: str) -> str:
    salt = secrets.token_bytes(16)
    rounds = 240_000
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, rounds)
    return "pbkdf2_sha256${}${}${}".format(
        rounds,
        base64.urlsafe_b64encode(salt).decode("ascii"),
        base64.urlsafe_b64encode(digest).decode("ascii"),
    )


def verify_password(password: str, stored: str) -> bool:
    try:
        algorithm, rounds_text, salt_text, digest_text = stored.split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        salt = base64.urlsafe_b64decode(salt_text)
        expected = base64.urlsafe_b64decode(digest_text)
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, int(rounds_text))
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


def clean_text(value, label: str, maximum: int, *, allow_newlines: bool = False, empty: bool = False) -> str:
    if not isinstance(value, str):
        raise ApiError(400, f"{label} must be text.")
    result = value.strip()
    if not empty and not result:
        raise ApiError(400, f"{label} is required.")
    if len(result) > maximum:
        raise ApiError(400, f"{label} is too long (maximum {maximum} characters).")
    if any(ord(char) < 32 and not (allow_newlines and char in "\n\r\t") for char in result):
        raise ApiError(400, f"{label} contains invalid characters.")
    return result


def clean_identifier(value) -> str:
    identifier = clean_text(value, "sign-in name", 254).casefold()
    if "@" not in identifier:
        raise ApiError(400, "Include @ in your sign-in name.")
    return identifier


def clean_account_email(value) -> str:
    email = clean_identifier(value)
    if REQUIRE_EMAIL_VERIFICATION and not REAL_EMAIL_RE.fullmatch(email):
        raise ApiError(400, "Enter an email address with a domain, such as name@example.com.")
    return email


def clean_interests(value, label: str) -> list[str]:
    if not isinstance(value, list) or len(value) > 30:
        raise ApiError(400, f"{label} must be a list of at most 30 items.")
    result = []
    seen = set()
    for item in value:
        item = clean_text(item, label + " item", 60)
        key = item.casefold()
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result


def clean_day(value) -> str:
    if not isinstance(value, str):
        raise ApiError(400, "day must be a weekday name.")
    day = value.strip().title()
    if day not in DAY_INDEX:
        raise ApiError(400, "day must be Monday through Sunday.")
    return day


def minutes(value: str) -> int:
    hour, minute = value.split(":")
    return int(hour) * 60 + int(minute)


def clean_time(value, label: str, *, allow_24: bool = False) -> str:
    if not isinstance(value, str) or not (TIME_RE.fullmatch(value) or (allow_24 and value == "24:00")):
        raise ApiError(400, f"{label} must use 24-hour HH:MM time.")
    return value


def clean_slot(value) -> dict:
    if not isinstance(value, dict):
        raise ApiError(400, "availability items must have day, start, and end.")
    day = clean_day(value.get("day"))
    start = clean_time(value.get("start"), "start")
    end = clean_time(value.get("end"), "end", allow_24=True)
    if minutes(start) >= minutes(end):
        raise ApiError(400, "availability end must be after start.")
    return {"day": day, "start": start, "end": end}


def clean_availability(value) -> list[dict]:
    if not isinstance(value, list) or len(value) > 28:
        raise ApiError(400, "availability must be a list of at most 28 time slots.")
    slots = [clean_slot(slot) for slot in value]
    distinct = {(slot["day"], slot["start"], slot["end"]): slot for slot in slots}
    return sorted(distinct.values(), key=lambda slot: (DAY_INDEX[slot["day"]], slot["start"], slot["end"]))


def public_user(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "email": row["email"],
        "hobbies": json.loads(row["hobbies_json"]),
        "activities": json.loads(row["activities_json"]),
        "availability": json.loads(row["availability_json"]),
    }


def shared_interests(first: dict, second: dict) -> tuple[list[str], list[str]]:
    first_hobbies = {item.casefold(): item for item in first["hobbies"]}
    first_activities = {item.casefold(): item for item in first["activities"]}
    second_hobbies = {item.casefold(): item for item in second["hobbies"]}
    second_activities = {item.casefold(): item for item in second["activities"]}
    first_all = first_hobbies | first_activities
    second_all = second_hobbies | second_activities
    common = first_all.keys() & second_all.keys()
    activities = sorted(
        (first_all[key] for key in common if key in first_activities or key in second_activities),
        key=str.casefold,
    )
    hobbies = sorted(
        (first_all[key] for key in common if key not in first_activities and key not in second_activities),
        key=str.casefold,
    )
    return hobbies, activities


def best_overlap(first: list[dict], second: list[dict]) -> dict | None:
    best = None
    best_key = None
    for one in first:
        for two in second:
            if one["day"] != two["day"]:
                continue
            start = max(one["start"], two["start"])
            end = min(one["end"], two["end"])
            duration = minutes(end) - minutes(start)
            if duration <= 0:
                continue
            key = (duration, -DAY_INDEX[one["day"]], -minutes(start))
            if best_key is None or key > best_key:
                best_key = key
                best = {"day": one["day"], "start": start, "end": end}
    return best


def activity_suggestion(first: dict, second: dict) -> dict | None:
    hobbies, activities = shared_interests(first, second)
    overlap = best_overlap(first["availability"], second["availability"])
    if not overlap or not (activities or hobbies):
        return None
    return {"activity": (activities or hobbies)[0], "overlap": overlap}


def invitation_dict(row: sqlite3.Row) -> dict:
    return {key: row[key] for key in (
        "id", "from_user_id", "from_name", "to_user_id", "to_name",
        "activity", "day", "start", "end", "message", "status", "created_at", "conversation_id",
    )}


def message_dict(row: sqlite3.Row) -> dict:
    return {key: row[key] for key in ("id", "conversation_id", "sender_id", "sender_name", "body", "created_at")}


def meet_message_dict(row: sqlite3.Row) -> dict:
    message = message_dict(row)
    message["conversation_id"] = f"meet-{row['conversation_id']}"
    return message


def event_message_dict(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"], "conversation_id": f"event-{row['event_id']}",
        "sender_id": row["sender_id"], "sender_name": row["sender_name"],
        "body": row["body"], "created_at": row["created_at"],
    }


class CampusHandler(BaseHTTPRequestHandler):
    server_version = "CampusConnect/0.1"
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_PATCH(self):
        self._handle("PATCH")

    def _handle(self, method: str) -> None:
        path = urlsplit(self.path).path
        try:
            if method in {"POST", "PATCH"}:
                origin = self.headers.get("Origin")
                if origin and urlsplit(origin).netloc != self.headers.get("Host"):
                    raise ApiError(403, "Cross-site requests are not allowed.")
            if path.startswith("/api/"):
                self._api(method, path)
            elif method == "GET":
                self._static(path)
            else:
                raise ApiError(404, "Not found.")
        except ApiError as exc:
            self._json(exc.status, {"error": exc.message})
        except sqlite3.IntegrityError:
            self._json(409, {"error": "That action conflicts with existing data."})
        except Exception as exc:
            self.log_error("Unhandled server error: %r", exc)
            self._json(500, {"error": "Something went wrong on the server."})

    def _json(self, status: int, payload: dict, *, cookie: str | list[str] | None = None) -> None:
        # Escaping HTML-significant characters makes JSON safe even if a client
        # accidentally embeds it in an HTML context.
        serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        for character, escape in (("&", "\\u0026"), ("<", "\\u003c"), (">", "\\u003e"), ("\u2028", "\\u2028"), ("\u2029", "\\u2029")):
            serialized = serialized.replace(character, escape)
        body = serialized.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if cookie is not None:
            for item in cookie if isinstance(cookie, list) else [cookie]:
                self.send_header("Set-Cookie", item)
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict:
        if self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
            raise ApiError(415, "Send application/json.")
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            raise ApiError(411, "Content-Length is required.")
        if length <= 0 or length > MAX_JSON_BYTES:
            raise ApiError(413, "JSON body is empty or too large.")
        try:
            data = json.loads(self.rfile.read(length))
        except (ValueError, UnicodeDecodeError):
            raise ApiError(400, "Invalid JSON.")
        if not isinstance(data, dict):
            raise ApiError(400, "JSON body must be an object.")
        return data

    def _cookie_value(self, name: str) -> str | None:
        raw = self.headers.get("Cookie", "")
        jar = cookies.SimpleCookie()
        try:
            jar.load(raw)
        except cookies.CookieError:
            return None
        morsel = jar.get(name)
        return morsel.value if morsel else None

    def _session_token(self) -> str | None:
        return self._cookie_value(SESSION_NAME)

    def _verification_token(self) -> str | None:
        return self._cookie_value(VERIFICATION_COOKIE_NAME)

    def _require_user(self, db: sqlite3.Connection) -> sqlite3.Row:
        token = self._session_token()
        if not token:
            raise ApiError(401, "Please sign in.")
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        row = db.execute(
            "SELECT users.* FROM sessions JOIN users ON users.id = sessions.user_id "
            "WHERE sessions.token_hash = ? AND sessions.expires_at > ?",
            (token_hash, int(time.time())),
        ).fetchone()
        if row is None or (REQUIRE_EMAIL_VERIFICATION and row["email_verified_at"] is None):
            raise ApiError(401, "Please sign in.")
        return row

    def _verification_cookie(self, token: str, max_age: int = VERIFICATION_CHALLENGE_SECONDS) -> str:
        jar = cookies.SimpleCookie()
        jar[VERIFICATION_COOKIE_NAME] = token
        jar[VERIFICATION_COOKIE_NAME]["path"] = "/api"
        jar[VERIFICATION_COOKIE_NAME]["max-age"] = str(max_age)
        jar[VERIFICATION_COOKIE_NAME]["httponly"] = True
        jar[VERIFICATION_COOKIE_NAME]["samesite"] = "Lax"
        if SECURE_SESSION_COOKIE:
            jar[VERIFICATION_COOKIE_NAME]["secure"] = True
        return jar.output(header="").strip()

    def _make_session(self, db: sqlite3.Connection, user_id: int) -> str:
        token = secrets.token_urlsafe(32)
        db.execute(
            "INSERT INTO sessions(token_hash, user_id, expires_at) VALUES (?, ?, ?)",
            (hashlib.sha256(token.encode("utf-8")).hexdigest(), user_id, int(time.time()) + SESSION_SECONDS),
        )
        jar = cookies.SimpleCookie()
        jar[SESSION_NAME] = token
        jar[SESSION_NAME]["path"] = "/"
        jar[SESSION_NAME]["max-age"] = str(SESSION_SECONDS)
        jar[SESSION_NAME]["httponly"] = True
        jar[SESSION_NAME]["samesite"] = "Lax"
        if SECURE_SESSION_COOKIE:
            jar[SESSION_NAME]["secure"] = True
        return jar.output(header="").strip()

    def _clear_session(self) -> str:
        jar = cookies.SimpleCookie()
        jar[SESSION_NAME] = ""
        jar[SESSION_NAME]["path"] = "/"
        jar[SESSION_NAME]["max-age"] = "0"
        jar[SESSION_NAME]["httponly"] = True
        jar[SESSION_NAME]["samesite"] = "Lax"
        if SECURE_SESSION_COOKIE:
            jar[SESSION_NAME]["secure"] = True
        return jar.output(header="").strip()

    def _begin_verification(self, db: sqlite3.Connection, user_id: int, email: str) -> str:
        now = int(time.time())
        existing = db.execute(
            "SELECT * FROM email_verifications WHERE user_id = ?", (user_id,)
        ).fetchone()
        challenge = secrets.token_urlsafe(32)
        challenge_hash = hashlib.sha256(challenge.encode("utf-8")).hexdigest()
        window_active = existing is not None and now - existing["window_started_at"] < VERIFICATION_SEND_WINDOW
        window_started = existing["window_started_at"] if window_active else now
        sent_count = existing["sends_in_window"] if window_active else 0
        can_send = (
            existing is None or
            (now - existing["last_sent_at"] >= VERIFICATION_SEND_COOLDOWN and sent_count < VERIFICATION_MAX_SENDS)
        )
        if can_send:
            code = f"{secrets.randbelow(1_000_000):06d}"
            code_hash = password_hash(code)
            if existing is None:
                db.execute(
                    "INSERT INTO email_verifications(user_id, code_hash, code_expires_at, attempts, "
                    "last_sent_at, window_started_at, sends_in_window, challenge_hash, challenge_expires_at) "
                    "VALUES (?, ?, ?, 0, ?, ?, 1, ?, ?)",
                    (user_id, code_hash, now + VERIFICATION_CODE_SECONDS, now, now,
                     challenge_hash, now + VERIFICATION_CHALLENGE_SECONDS),
                )
            else:
                db.execute(
                    "UPDATE email_verifications SET code_hash = ?, code_expires_at = ?, attempts = 0, "
                    "last_sent_at = ?, window_started_at = ?, sends_in_window = ?, "
                    "challenge_hash = ?, challenge_expires_at = ? WHERE user_id = ?",
                    (code_hash, now + VERIFICATION_CODE_SECONDS, now, window_started,
                     sent_count + 1, challenge_hash, now + VERIFICATION_CHALLENGE_SECONDS, user_id),
                )
            send_verification_code(email, code)
        else:
            db.execute(
                "UPDATE email_verifications SET challenge_hash = ?, challenge_expires_at = ? "
                "WHERE user_id = ?",
                (challenge_hash, now + VERIFICATION_CHALLENGE_SECONDS, user_id),
            )
        return self._verification_cookie(challenge)

    def _has_verification_challenge(self, row: sqlite3.Row) -> bool:
        token = self._verification_token()
        if not token or row["challenge_expires_at"] <= int(time.time()):
            return False
        actual = hashlib.sha256(token.encode("utf-8")).hexdigest()
        return hmac.compare_digest(actual, row["challenge_hash"])

    def _api(self, method: str, path: str) -> None:
        if method == "GET" and path == "/api/health":
            return self._json(200, {"ok": True})
        if method == "GET" and path == "/api/config":
            return self._json(200, {"email_verification_required": REQUIRE_EMAIL_VERIFICATION})
        with database(self.server.db_path) as db:
            if method == "POST" and path == "/api/register":
                return self._register(db)
            if method == "POST" and path == "/api/login":
                return self._login(db)
            if method == "POST" and path == "/api/logout":
                return self._logout(db)
            if REQUIRE_EMAIL_VERIFICATION and method == "POST" and path == "/api/verify-email":
                return self._verify_email(db)
            if REQUIRE_EMAIL_VERIFICATION and method == "POST" and path == "/api/resend-verification":
                return self._resend_verification(db)
            user = self._require_user(db)
            if method == "GET" and path == "/api/me":
                return self._json(200, {"user": public_user(user)})
            if method == "PATCH" and path == "/api/profile":
                return self._profile(db, user)
            if method == "GET" and path == "/api/match":
                return self._match(db, user)
            if path == "/api/events":
                if method == "GET":
                    return self._events(db, user)
                if method == "POST":
                    return self._create_event(db, user)
            if method == "POST" and path == "/api/events/join":
                return self._join_event(db, user)
            event_match = re.fullmatch(r"/api/events/([1-9][0-9]*)", path)
            if method == "GET" and event_match:
                return self._event_details(db, user, int(event_match.group(1)))
            meet_match = re.fullmatch(r"/api/events/([1-9][0-9]*)/meet-again", path)
            if method == "POST" and meet_match:
                return self._meet_again(db, user, int(meet_match.group(1)))
            if method == "GET" and path == "/api/meet-again":
                return self._meet_again_connections(db, user)
            if path == "/api/invitations":
                if method == "GET":
                    return self._invitations(db, user)
                if method == "POST":
                    return self._invite(db, user)
            response_match = re.fullmatch(r"/api/invitations/([1-9][0-9]*)/respond", path)
            if method == "POST" and response_match:
                return self._respond(db, user, int(response_match.group(1)))
            if method == "GET" and path == "/api/conversations":
                return self._conversations(db, user)
            plans_match = re.fullmatch(r"/api/conversations/((?:[1-9][0-9]*|meet-[1-9][0-9]*))/plans", path)
            if plans_match:
                conversation_key = plans_match.group(1)
                if method == "GET":
                    return self._plans(db, user, conversation_key)
                if method == "POST":
                    return self._propose_plan(db, user, conversation_key)
            plan_response_match = re.fullmatch(r"/api/plans/([1-9][0-9]*)/respond", path)
            if method == "POST" and plan_response_match:
                return self._respond_to_plan(db, user, int(plan_response_match.group(1)))
            messages_match = re.fullmatch(r"/api/conversations/((?:[1-9][0-9]*|meet-[1-9][0-9]*|event-[1-9][0-9]*))/messages", path)
            if messages_match:
                conversation_key = messages_match.group(1)
                if conversation_key.startswith("event-"):
                    event_id = int(conversation_key[6:])
                    if method == "GET":
                        return self._event_messages(db, user, event_id)
                    if method == "POST":
                        return self._send_event_message(db, user, event_id)
                    raise ApiError(404, "Not found.")
                if conversation_key.startswith("meet-"):
                    conversation_id = int(conversation_key[5:])
                    if method == "GET":
                        return self._meet_messages(db, user, conversation_id)
                    if method == "POST":
                        return self._send_meet_message(db, user, conversation_id)
                    raise ApiError(404, "Not found.")
                conversation_id = int(conversation_key)
                if method == "GET":
                    return self._messages(db, user, conversation_id)
                if method == "POST":
                    return self._send_message(db, user, conversation_id)
            raise ApiError(404, "Not found.")

    def _register(self, db: sqlite3.Connection) -> None:
        body = self._body()
        name = clean_text(body.get("name"), "name", 80)
        email = clean_account_email(body.get("email"))
        password = body.get("password")
        if not isinstance(password, str) or not 8 <= len(password) <= 128:
            raise ApiError(400, "Password must be 8 to 128 characters.")
        if db.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
            raise ApiError(409, "An account already uses that email address.")
        cursor = db.execute(
            "INSERT INTO users(name, email, password_hash, created_at) VALUES (?, ?, ?, ?)",
            (name, email, password_hash(password), now_iso()),
        )
        user = db.execute("SELECT * FROM users WHERE id = ?", (cursor.lastrowid,)).fetchone()
        if REQUIRE_EMAIL_VERIFICATION:
            challenge_cookie = self._begin_verification(db, user["id"], email)
            return self._json(202, {"verification_required": True, "email": email}, cookie=challenge_cookie)
        cookie = self._make_session(db, user["id"])
        self._json(201, {"user": public_user(user)}, cookie=cookie)

    def _login(self, db: sqlite3.Connection) -> None:
        body = self._body()
        email = clean_account_email(body.get("email"))
        password = body.get("password")
        if not isinstance(password, str):
            raise ApiError(400, "password must be text.")
        user = db.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        if user is None or not verify_password(password, user["password_hash"]):
            raise ApiError(401, "Email or password is incorrect.")
        if REQUIRE_EMAIL_VERIFICATION and user["email_verified_at"] is None:
            challenge_cookie = self._begin_verification(db, user["id"], email)
            return self._json(403, {
                "verification_required": True, "email": email,
                "error": "Verify your email before signing in.",
            }, cookie=challenge_cookie)
        cookie = self._make_session(db, user["id"])
        self._json(200, {"user": public_user(user)}, cookie=cookie)

    def _verify_email(self, db: sqlite3.Connection) -> None:
        body = self._body()
        email = clean_account_email(body.get("email"))
        code = body.get("code")
        if not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code):
            raise ApiError(400, "Enter the six-digit verification code.")
        db.execute("BEGIN IMMEDIATE")
        user = db.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        verification = None if user is None else db.execute(
            "SELECT * FROM email_verifications WHERE user_id = ?", (user["id"],)
        ).fetchone()
        if user is None or user["email_verified_at"] is not None or verification is None:
            raise ApiError(400, "Invalid or expired verification code.")
        if not self._has_verification_challenge(verification):
            raise ApiError(400, "Invalid or expired verification code.")
        if verification["attempts"] >= VERIFICATION_MAX_ATTEMPTS:
            raise ApiError(429, "Too many attempts. Request another code later.")
        if verification["code_expires_at"] <= int(time.time()):
            raise ApiError(400, "Invalid or expired verification code.")
        if not verify_password(code, verification["code_hash"]):
            db.execute(
                "UPDATE email_verifications SET attempts = attempts + 1 WHERE user_id = ?",
                (user["id"],),
            )
            return self._json(400, {"error": "Invalid or expired verification code."})
        db.execute("UPDATE users SET email_verified_at = ? WHERE id = ?", (now_iso(), user["id"]))
        db.execute("DELETE FROM email_verifications WHERE user_id = ?", (user["id"],))
        db.execute("DELETE FROM sessions WHERE user_id = ?", (user["id"],))
        updated = db.execute("SELECT * FROM users WHERE id = ?", (user["id"],)).fetchone()
        session_cookie = self._make_session(db, user["id"])
        self._json(200, {"user": public_user(updated)}, cookie=[
            session_cookie, self._verification_cookie("", max_age=0),
        ])

    def _resend_verification(self, db: sqlite3.Connection) -> None:
        body = self._body()
        response = {"ok": True, "message": "If this address needs verification, a code will be sent."}
        try:
            email = clean_account_email(body.get("email"))
        except ApiError:
            return self._json(200, response)
        user = db.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        verification = None if user is None else db.execute(
            "SELECT * FROM email_verifications WHERE user_id = ?", (user["id"],)
        ).fetchone()
        if user is None or user["email_verified_at"] is not None or verification is None:
            return self._json(200, response)
        if not self._has_verification_challenge(verification):
            return self._json(200, response)
        challenge_cookie = self._begin_verification(db, user["id"], email)
        self._json(200, response, cookie=challenge_cookie)

    def _logout(self, db: sqlite3.Connection) -> None:
        token = self._session_token()
        if token:
            db.execute("DELETE FROM sessions WHERE token_hash = ?", (hashlib.sha256(token.encode("utf-8")).hexdigest(),))
        self._json(200, {"ok": True}, cookie=self._clear_session())

    def _profile(self, db: sqlite3.Connection, user: sqlite3.Row) -> None:
        body = self._body()
        updates = {}
        if "hobbies" in body:
            updates["hobbies_json"] = json.dumps(clean_interests(body["hobbies"], "hobbies"), ensure_ascii=False)
        if "activities" in body:
            updates["activities_json"] = json.dumps(clean_interests(body["activities"], "activities"), ensure_ascii=False)
        if "availability" in body:
            updates["availability_json"] = json.dumps(clean_availability(body["availability"]), ensure_ascii=False)
        if not updates:
            raise ApiError(400, "Provide hobbies, activities, or availability.")
        assignments = ", ".join(f"{column} = ?" for column in updates)
        db.execute(f"UPDATE users SET {assignments} WHERE id = ?", (*updates.values(), user["id"]))
        updated = db.execute("SELECT * FROM users WHERE id = ?", (user["id"],)).fetchone()
        self._json(200, {"user": public_user(updated)})

    def _match(self, db: sqlite3.Connection, user: sqlite3.Row) -> None:
        current = public_user(user)
        if not current["availability"] or not (current["hobbies"] or current["activities"]):
            return self._json(200, {"match": None})
        best = None
        best_key = None
        for row in db.execute("SELECT * FROM users WHERE id <> ?", (user["id"],)):
            candidate = public_user(row)
            hobbies, activities = shared_interests(current, candidate)
            overlap = best_overlap(current["availability"], candidate["availability"])
            if not (hobbies or activities) or overlap is None:
                continue
            duration = minutes(overlap["end"]) - minutes(overlap["start"])
            score = round(len(activities) * 10 + len(hobbies) * 5 + min(duration, 180) / 60, 2)
            key = (score, duration, -candidate["id"])
            if best_key is None or key > best_key:
                best_key = key
                best = {
                    "id": candidate["id"], "name": candidate["name"],
                    "shared_hobbies": hobbies, "shared_activities": activities,
                    "overlap": overlap, "score": score,
                }
        self._json(200, {"match": best})

    def _event_row(self, db: sqlite3.Connection, event_id: int) -> sqlite3.Row | None:
        return db.execute(
            "SELECT e.*, COUNT(a.user_id) AS attendee_count FROM events e "
            "LEFT JOIN event_attendees a ON a.event_id = e.id "
            "WHERE e.id = ? GROUP BY e.id",
            (event_id,),
        ).fetchone()

    def _event_object(self, row: sqlite3.Row) -> dict:
        return {key: row[key] for key in ("id", "name", "code", "attendee_count", "created_at")}

    def _require_event_member(self, db: sqlite3.Connection, event_id: int, user_id: int) -> sqlite3.Row:
        row = self._event_row(db, event_id)
        member = db.execute(
            "SELECT 1 FROM event_attendees WHERE event_id = ? AND user_id = ?",
            (event_id, user_id),
        ).fetchone()
        if row is None or member is None:
            raise ApiError(404, "Event not found.")
        return row

    def _create_event(self, db: sqlite3.Connection, user: sqlite3.Row) -> None:
        body = self._body()
        name = clean_text(body.get("name"), "event name", 100)
        alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
        for _ in range(8):
            code = "".join(secrets.choice(alphabet) for _ in range(8))
            try:
                cursor = db.execute(
                    "INSERT INTO events(name, code, creator_user_id, created_at) VALUES (?, ?, ?, ?)",
                    (name, code, user["id"], now_iso()),
                )
                break
            except sqlite3.IntegrityError:
                continue
        else:
            raise ApiError(500, "Could not create an event code. Please try again.")
        db.execute(
            "INSERT INTO event_attendees(event_id, user_id, joined_at) VALUES (?, ?, ?)",
            (cursor.lastrowid, user["id"], now_iso()),
        )
        self._json(201, {"event": self._event_object(self._event_row(db, cursor.lastrowid))})

    def _join_event(self, db: sqlite3.Connection, user: sqlite3.Row) -> None:
        body = self._body()
        code = clean_text(body.get("code"), "event code", 12).upper()
        if not re.fullmatch(r"[A-Z0-9]{6,12}", code):
            raise ApiError(400, "Enter a valid event code.")
        event = db.execute("SELECT id FROM events WHERE code = ?", (code,)).fetchone()
        if event is None:
            raise ApiError(404, "Event code not found.")
        db.execute(
            "INSERT OR IGNORE INTO event_attendees(event_id, user_id, joined_at) VALUES (?, ?, ?)",
            (event["id"], user["id"], now_iso()),
        )
        self._json(200, {"event": self._event_object(self._event_row(db, event["id"]))})

    def _events(self, db: sqlite3.Connection, user: sqlite3.Row) -> None:
        rows = db.execute(
            "SELECT e.*, (SELECT COUNT(*) FROM event_attendees a2 WHERE a2.event_id = e.id) "
            "AS attendee_count FROM events e JOIN event_attendees a ON a.event_id = e.id "
            "WHERE a.user_id = ? ORDER BY e.id DESC",
            (user["id"],),
        ).fetchall()
        self._json(200, {"events": [self._event_object(row) for row in rows]})

    def _event_details(self, db: sqlite3.Connection, user: sqlite3.Row, event_id: int) -> None:
        event = self._require_event_member(db, event_id, user["id"])
        attendees = db.execute(
            "SELECT u.id, u.name FROM event_attendees a JOIN users u ON u.id = a.user_id "
            "WHERE a.event_id = ? ORDER BY a.joined_at, u.id",
            (event_id,),
        ).fetchall()
        selected = {
            row["to_user_id"] for row in db.execute(
                "SELECT to_user_id FROM meet_selections WHERE event_id = ? AND from_user_id = ?",
                (event_id, user["id"]),
            )
        }
        inbound = {
            row["from_user_id"] for row in db.execute(
                "SELECT from_user_id FROM meet_selections WHERE event_id = ? AND to_user_id = ?",
                (event_id, user["id"]),
            )
        }
        self._json(200, {
            "event": self._event_object(event),
            "attendees": [
                {
                    "id": row["id"], "name": row["name"],
                    "selected_by_me": row["id"] in selected,
                    "mutual": row["id"] in selected and row["id"] in inbound,
                }
                for row in attendees
            ],
        })

    def _meet_again(self, db: sqlite3.Connection, user: sqlite3.Row, event_id: int) -> None:
        body = self._body()
        to_user_id = body.get("to_user_id")
        if type(to_user_id) is not int or to_user_id <= 0:
            raise ApiError(400, "to_user_id must be a student ID.")
        if to_user_id == user["id"]:
            raise ApiError(400, "Choose another attendee.")
        self._require_event_member(db, event_id, user["id"])
        target_is_member = db.execute(
            "SELECT 1 FROM event_attendees WHERE event_id = ? AND user_id = ?",
            (event_id, to_user_id),
        ).fetchone()
        if target_is_member is None:
            raise ApiError(404, "Attendee not found.")
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "INSERT OR IGNORE INTO meet_selections(event_id, from_user_id, to_user_id, created_at) "
            "VALUES (?, ?, ?, ?)",
            (event_id, user["id"], to_user_id, now_iso()),
        )
        reciprocal = db.execute(
            "SELECT 1 FROM meet_selections WHERE event_id = ? AND from_user_id = ? AND to_user_id = ?",
            (event_id, to_user_id, user["id"]),
        ).fetchone()
        if reciprocal is None:
            return self._json(200, {"status": "waiting", "connection": None})
        first_id, second_id = sorted((user["id"], to_user_id))
        db.execute(
            "INSERT OR IGNORE INTO meet_conversations(event_id, user_a_id, user_b_id, created_at) "
            "VALUES (?, ?, ?, ?)",
            (event_id, first_id, second_id, now_iso()),
        )
        conversation = db.execute(
            "SELECT id FROM meet_conversations WHERE event_id = ? AND user_a_id = ? AND user_b_id = ?",
            (event_id, first_id, second_id),
        ).fetchone()
        self._json(200, {
            "status": "mutual",
            "connection": self._meet_connection(db, conversation["id"], user["id"]),
        })

    def _suggestion_for_users(self, db: sqlite3.Connection, first_id: int, second_id: int) -> dict | None:
        first = db.execute("SELECT * FROM users WHERE id = ?", (first_id,)).fetchone()
        second = db.execute("SELECT * FROM users WHERE id = ?", (second_id,)).fetchone()
        return activity_suggestion(public_user(first), public_user(second))

    def _meet_connection(self, db: sqlite3.Connection, conversation_id: int, user_id: int) -> dict | None:
        row = db.execute(
            "SELECT c.id, c.created_at, e.id AS event_id, e.name AS event_name, "
            "CASE WHEN c.user_a_id = ? THEN ub.id ELSE ua.id END AS other_id, "
            "CASE WHEN c.user_a_id = ? THEN ub.name ELSE ua.name END AS other_name "
            "FROM meet_conversations c JOIN events e ON e.id = c.event_id "
            "JOIN users ua ON ua.id = c.user_a_id JOIN users ub ON ub.id = c.user_b_id "
            "WHERE c.id = ? AND (c.user_a_id = ? OR c.user_b_id = ?)",
            (user_id, user_id, conversation_id, user_id, user_id),
        ).fetchone()
        if row is None:
            return None
        suggestion = self._suggestion_for_users(db, user_id, row["other_id"])
        return {
            "id": row["id"],
            "other_user": {"id": row["other_id"], "name": row["other_name"]},
            "event": {"id": row["event_id"], "name": row["event_name"]},
            "suggestion": suggestion,
            "conversation_id": f"meet-{row['id']}",
            "created_at": row["created_at"],
        }

    def _meet_again_connections(self, db: sqlite3.Connection, user: sqlite3.Row) -> None:
        ids = db.execute(
            "SELECT id FROM meet_conversations WHERE user_a_id = ? OR user_b_id = ? ORDER BY id DESC",
            (user["id"], user["id"]),
        ).fetchall()
        self._json(200, {"connections": [self._meet_connection(db, row["id"], user["id"]) for row in ids]})

    def _invitation_row(self, db: sqlite3.Connection, invitation_id: int) -> sqlite3.Row | None:
        return db.execute(
            "SELECT i.*, fu.name AS from_name, tu.name AS to_name, c.id AS conversation_id "
            "FROM invitations i JOIN users fu ON fu.id = i.from_user_id "
            "JOIN users tu ON tu.id = i.to_user_id "
            "LEFT JOIN conversations c ON c.invitation_id = i.id WHERE i.id = ?",
            (invitation_id,),
        ).fetchone()

    def _invitations(self, db: sqlite3.Connection, user: sqlite3.Row) -> None:
        rows = db.execute(
            "SELECT i.*, fu.name AS from_name, tu.name AS to_name, c.id AS conversation_id "
            "FROM invitations i JOIN users fu ON fu.id = i.from_user_id "
            "JOIN users tu ON tu.id = i.to_user_id "
            "LEFT JOIN conversations c ON c.invitation_id = i.id "
            "WHERE i.from_user_id = ? OR i.to_user_id = ? ORDER BY i.id DESC",
            (user["id"], user["id"]),
        ).fetchall()
        self._json(200, {
            "incoming": [invitation_dict(row) for row in rows if row["to_user_id"] == user["id"]],
            "outgoing": [invitation_dict(row) for row in rows if row["from_user_id"] == user["id"]],
        })

    def _invite(self, db: sqlite3.Connection, user: sqlite3.Row) -> None:
        body = self._body()
        to_user_id = body.get("to_user_id")
        if type(to_user_id) is not int or to_user_id <= 0:
            raise ApiError(400, "to_user_id must be a user ID.")
        if to_user_id == user["id"]:
            raise ApiError(400, "You cannot invite yourself.")
        activity = clean_text(body.get("activity"), "activity", 60)
        day = clean_day(body.get("day"))
        start = clean_time(body.get("start"), "start")
        end = clean_time(body.get("end"), "end", allow_24=True)
        if minutes(start) >= minutes(end):
            raise ApiError(400, "end must be after start.")
        message = clean_text(body.get("message", ""), "message", 500, allow_newlines=True, empty=True)
        target = db.execute("SELECT * FROM users WHERE id = ?", (to_user_id,)).fetchone()
        if target is None:
            raise ApiError(404, "Student not found.")
        sender_profile = public_user(user)
        target_profile = public_user(target)
        hobbies, activities = shared_interests(sender_profile, target_profile)
        if activity.casefold() not in {item.casefold() for item in hobbies + activities}:
            raise ApiError(400, "Choose an interest you both share.")
        invited_slot = {"day": day, "start": start, "end": end}
        if best_overlap([invited_slot], sender_profile["availability"]) != invited_slot or best_overlap([invited_slot], target_profile["availability"]) != invited_slot:
            raise ApiError(400, "Choose a time when you are both available.")
        duplicate = db.execute(
            "SELECT 1 FROM invitations WHERE from_user_id = ? AND to_user_id = ? "
            "AND activity = ? AND day = ? AND start = ? AND end = ? AND status = 'pending'",
            (user["id"], to_user_id, activity, day, start, end),
        ).fetchone()
        if duplicate:
            raise ApiError(409, "You already sent that invitation.")
        cursor = db.execute(
            "INSERT INTO invitations(from_user_id, to_user_id, activity, day, start, end, message, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (user["id"], to_user_id, activity, day, start, end, message, now_iso()),
        )
        self._json(201, {"invitation": invitation_dict(self._invitation_row(db, cursor.lastrowid))})

    def _respond(self, db: sqlite3.Connection, user: sqlite3.Row, invitation_id: int) -> None:
        body = self._body()
        accept = body.get("accept")
        if type(accept) is not bool:
            raise ApiError(400, "accept must be true or false.")
        db.execute("BEGIN IMMEDIATE")
        invitation = db.execute("SELECT * FROM invitations WHERE id = ?", (invitation_id,)).fetchone()
        if invitation is None or invitation["to_user_id"] != user["id"]:
            raise ApiError(404, "Invitation not found.")
        if invitation["status"] != "pending":
            raise ApiError(409, "That invitation has already been answered.")
        db.execute(
            "UPDATE invitations SET status = ?, responded_at = ? WHERE id = ?",
            ("accepted" if accept else "declined", now_iso(), invitation_id),
        )
        conversation = None
        if accept:
            cursor = db.execute(
                "INSERT INTO conversations(invitation_id, user_a_id, user_b_id, created_at) "
                "VALUES (?, ?, ?, ?)",
                (invitation_id, invitation["from_user_id"], invitation["to_user_id"], now_iso()),
            )
            conversation = self._conversation(db, cursor.lastrowid, user["id"])
        self._json(200, {"invitation": invitation_dict(self._invitation_row(db, invitation_id)), "conversation": conversation})

    def _conversation(self, db: sqlite3.Connection, conversation_id: int, user_id: int) -> dict | None:
        row = db.execute(
            "SELECT c.*, i.activity, i.day, i.start, i.end, "
            "CASE WHEN c.user_a_id = ? THEN ub.id ELSE ua.id END AS other_id, "
            "CASE WHEN c.user_a_id = ? THEN ub.name ELSE ua.name END AS other_name "
            "FROM conversations c JOIN invitations i ON i.id = c.invitation_id "
            "JOIN users ua ON ua.id = c.user_a_id JOIN users ub ON ub.id = c.user_b_id "
            "WHERE c.id = ? AND (c.user_a_id = ? OR c.user_b_id = ?)",
            (user_id, user_id, conversation_id, user_id, user_id),
        ).fetchone()
        if row is None:
            return None
        last = db.execute(
            "SELECT m.*, u.name AS sender_name FROM messages m JOIN users u ON u.id = m.sender_id "
            "WHERE m.conversation_id = ? ORDER BY m.id DESC LIMIT 1",
            (conversation_id,),
        ).fetchone()
        return {
            "id": row["id"], "other_user": {"id": row["other_id"], "name": row["other_name"]},
            "activity": row["activity"], "day": row["day"], "start": row["start"], "end": row["end"],
            "last_message": message_dict(last) if last else None, "created_at": row["created_at"],
            "source": "activity", "event_name": None,
            "suggestion": self._suggestion_for_users(db, user_id, row["other_id"]),
        }

    def _meet_conversation(self, db: sqlite3.Connection, conversation_id: int, user_id: int) -> dict | None:
        connection = self._meet_connection(db, conversation_id, user_id)
        if connection is None:
            return None
        last = db.execute(
            "SELECT m.*, u.name AS sender_name FROM meet_messages m JOIN users u ON u.id = m.sender_id "
            "WHERE m.conversation_id = ? ORDER BY m.id DESC LIMIT 1",
            (conversation_id,),
        ).fetchone()
        suggestion = connection["suggestion"]
        overlap = suggestion["overlap"] if suggestion else None
        return {
            "id": connection["conversation_id"],
            "other_user": connection["other_user"],
            "activity": suggestion["activity"] if suggestion else None,
            "day": overlap["day"] if overlap else None,
            "start": overlap["start"] if overlap else None,
            "end": overlap["end"] if overlap else None,
            "last_message": meet_message_dict(last) if last else None,
            "created_at": connection["created_at"],
            "source": "meet_again", "event_name": connection["event"]["name"],
            "suggestion": suggestion,
        }

    def _event_group_conversation(self, db: sqlite3.Connection, event: sqlite3.Row) -> dict:
        last = db.execute(
            "SELECT m.*, u.name AS sender_name FROM event_messages m JOIN users u ON u.id = m.sender_id "
            "WHERE m.event_id = ? ORDER BY m.id DESC LIMIT 1",
            (event["id"],),
        ).fetchone()
        return {
            "id": f"event-{event['id']}", "source": "event_group",
            "title": event["name"], "event_name": event["name"],
            "member_count": event["member_count"], "other_user": None,
            "activity": None, "day": None, "start": None, "end": None,
            "last_message": event_message_dict(last) if last else None,
            "created_at": event["created_at"],
        }

    def _conversations(self, db: sqlite3.Connection, user: sqlite3.Row) -> None:
        ids = db.execute(
            "SELECT id FROM conversations WHERE user_a_id = ? OR user_b_id = ? ORDER BY id DESC",
            (user["id"], user["id"]),
        ).fetchall()
        conversations = [self._conversation(db, row["id"], user["id"]) for row in ids]
        meet_ids = db.execute(
            "SELECT id FROM meet_conversations WHERE user_a_id = ? OR user_b_id = ? ORDER BY id DESC",
            (user["id"], user["id"]),
        ).fetchall()
        conversations.extend(self._meet_conversation(db, row["id"], user["id"]) for row in meet_ids)
        event_rows = db.execute(
            "SELECT e.id, e.name, e.created_at, "
            "(SELECT COUNT(*) FROM event_attendees members WHERE members.event_id = e.id) AS member_count "
            "FROM events e JOIN event_attendees joined ON joined.event_id = e.id "
            "WHERE joined.user_id = ? ORDER BY e.id DESC",
            (user["id"],),
        ).fetchall()
        conversations.extend(self._event_group_conversation(db, row) for row in event_rows)
        conversations.sort(key=lambda item: (item["last_message"] or {}).get("created_at", item["created_at"]), reverse=True)
        pending_count = db.execute(
            "SELECT COUNT(*) FROM followup_plans WHERE to_user_id = ? AND status = 'pending'",
            (user["id"],),
        ).fetchone()[0]
        self._json(200, {"conversations": conversations, "pending_plan_count": pending_count})

    def _plan_conversation(self, db: sqlite3.Connection, user_id: int, key: str) -> tuple[str, int, int]:
        is_meet = key.startswith("meet-")
        table = "meet_conversations" if is_meet else "conversations"
        conversation_id = int(key[5:]) if is_meet else int(key)
        row = db.execute(
            f"SELECT user_a_id, user_b_id FROM {table} WHERE id = ?",
            (conversation_id,),
        ).fetchone()
        if row is None or user_id not in (row["user_a_id"], row["user_b_id"]):
            raise ApiError(404, "Conversation not found.")
        other_id = row["user_b_id"] if user_id == row["user_a_id"] else row["user_a_id"]
        return ("meet_conversation_id" if is_meet else "conversation_id", conversation_id, other_id)

    def _plan_object(self, row: sqlite3.Row) -> dict:
        conversation_key = row["conversation_id"] if row["conversation_id"] is not None else f"meet-{row['meet_conversation_id']}"
        return {
            "id": row["id"], "conversation_id": conversation_key,
            "from_user_id": row["from_user_id"], "to_user_id": row["to_user_id"],
            "activity": row["activity"], "day": row["day"], "start": row["start"], "end": row["end"],
            "status": row["status"], "created_at": row["created_at"], "responded_at": row["responded_at"],
        }

    def _plans(self, db: sqlite3.Connection, user: sqlite3.Row, key: str) -> None:
        column, conversation_id, _ = self._plan_conversation(db, user["id"], key)
        rows = db.execute(
            f"SELECT * FROM followup_plans WHERE {column} = ? ORDER BY id DESC",
            (conversation_id,),
        ).fetchall()
        self._json(200, {"plans": [self._plan_object(row) for row in rows]})

    def _propose_plan(self, db: sqlite3.Connection, user: sqlite3.Row, key: str) -> None:
        body = self._body()
        column, conversation_id, other_id = self._plan_conversation(db, user["id"], key)
        activity = clean_text(body.get("activity"), "activity", 60)
        day = clean_day(body.get("day"))
        start = clean_time(body.get("start"), "start")
        end = clean_time(body.get("end"), "end", allow_24=True)
        if minutes(start) >= minutes(end):
            raise ApiError(400, "end must be after start.")
        other_row = db.execute("SELECT * FROM users WHERE id = ?", (other_id,)).fetchone()
        first_profile, second_profile = public_user(user), public_user(other_row)
        hobbies, activities = shared_interests(first_profile, second_profile)
        activity_key = activity.casefold()
        if activity_key not in {item.casefold() for item in hobbies + activities}:
            raise ApiError(400, "Choose an interest you both share.")
        proposed_slot = {"day": day, "start": start, "end": end}
        if (
            best_overlap([proposed_slot], first_profile["availability"]) != proposed_slot
            or best_overlap([proposed_slot], second_profile["availability"]) != proposed_slot
        ):
            raise ApiError(400, "Choose a time when you are both available.")
        duplicate = db.execute(
            f"SELECT 1 FROM followup_plans WHERE {column} = ? AND activity_key = ? "
            "AND day = ? AND start = ? AND end = ? AND status = 'pending'",
            (conversation_id, activity_key, day, start, end),
        ).fetchone()
        if duplicate:
            raise ApiError(409, "That plan is already pending.")
        values = (
            conversation_id, user["id"], other_id, activity, activity_key,
            day, start, end, now_iso(),
        )
        cursor = db.execute(
            f"INSERT INTO followup_plans({column}, from_user_id, to_user_id, activity, activity_key, "
            "day, start, end, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            values,
        )
        row = db.execute("SELECT * FROM followup_plans WHERE id = ?", (cursor.lastrowid,)).fetchone()
        self._json(201, {"plan": self._plan_object(row)})

    def _respond_to_plan(self, db: sqlite3.Connection, user: sqlite3.Row, plan_id: int) -> None:
        body = self._body()
        accept = body.get("accept")
        if type(accept) is not bool:
            raise ApiError(400, "accept must be true or false.")
        db.execute("BEGIN IMMEDIATE")
        plan = db.execute("SELECT * FROM followup_plans WHERE id = ?", (plan_id,)).fetchone()
        if plan is None or plan["to_user_id"] != user["id"]:
            raise ApiError(404, "Plan not found.")
        if plan["status"] != "pending":
            raise ApiError(409, "That plan has already been answered.")
        db.execute(
            "UPDATE followup_plans SET status = ?, responded_at = ? WHERE id = ?",
            ("accepted" if accept else "declined", now_iso(), plan_id),
        )
        updated = db.execute("SELECT * FROM followup_plans WHERE id = ?", (plan_id,)).fetchone()
        self._json(200, {"plan": self._plan_object(updated)})

    def _require_conversation(self, db: sqlite3.Connection, user_id: int, conversation_id: int) -> None:
        if self._conversation(db, conversation_id, user_id) is None:
            raise ApiError(404, "Conversation not found.")

    def _messages(self, db: sqlite3.Connection, user: sqlite3.Row, conversation_id: int) -> None:
        self._require_conversation(db, user["id"], conversation_id)
        rows = db.execute(
            "SELECT m.*, u.name AS sender_name FROM messages m JOIN users u ON u.id = m.sender_id "
            "WHERE m.conversation_id = ? ORDER BY m.id DESC LIMIT 500",
            (conversation_id,),
        ).fetchall()
        self._json(200, {"messages": [message_dict(row) for row in reversed(rows)]})

    def _send_message(self, db: sqlite3.Connection, user: sqlite3.Row, conversation_id: int) -> None:
        body = self._body()
        text = clean_text(body.get("body"), "message", 2000, allow_newlines=True)
        self._require_conversation(db, user["id"], conversation_id)
        cursor = db.execute(
            "INSERT INTO messages(conversation_id, sender_id, body, created_at) VALUES (?, ?, ?, ?)",
            (conversation_id, user["id"], text, now_iso()),
        )
        row = db.execute(
            "SELECT m.*, u.name AS sender_name FROM messages m JOIN users u ON u.id = m.sender_id WHERE m.id = ?",
            (cursor.lastrowid,),
        ).fetchone()
        self._json(201, {"message": message_dict(row)})

    def _require_meet_conversation(self, db: sqlite3.Connection, user_id: int, conversation_id: int) -> None:
        if self._meet_conversation(db, conversation_id, user_id) is None:
            raise ApiError(404, "Conversation not found.")

    def _meet_messages(self, db: sqlite3.Connection, user: sqlite3.Row, conversation_id: int) -> None:
        self._require_meet_conversation(db, user["id"], conversation_id)
        rows = db.execute(
            "SELECT m.*, u.name AS sender_name FROM meet_messages m JOIN users u ON u.id = m.sender_id "
            "WHERE m.conversation_id = ? ORDER BY m.id DESC LIMIT 500",
            (conversation_id,),
        ).fetchall()
        self._json(200, {"messages": [meet_message_dict(row) for row in reversed(rows)]})

    def _send_meet_message(self, db: sqlite3.Connection, user: sqlite3.Row, conversation_id: int) -> None:
        body = self._body()
        text = clean_text(body.get("body"), "message", 2000, allow_newlines=True)
        self._require_meet_conversation(db, user["id"], conversation_id)
        cursor = db.execute(
            "INSERT INTO meet_messages(conversation_id, sender_id, body, created_at) VALUES (?, ?, ?, ?)",
            (conversation_id, user["id"], text, now_iso()),
        )
        row = db.execute(
            "SELECT m.*, u.name AS sender_name FROM meet_messages m JOIN users u ON u.id = m.sender_id WHERE m.id = ?",
            (cursor.lastrowid,),
        ).fetchone()
        self._json(201, {"message": meet_message_dict(row)})

    def _event_messages(self, db: sqlite3.Connection, user: sqlite3.Row, event_id: int) -> None:
        self._require_event_member(db, event_id, user["id"])
        rows = db.execute(
            "SELECT m.*, u.name AS sender_name FROM event_messages m JOIN users u ON u.id = m.sender_id "
            "WHERE m.event_id = ? ORDER BY m.id DESC LIMIT 500",
            (event_id,),
        ).fetchall()
        self._json(200, {"messages": [event_message_dict(row) for row in reversed(rows)]})

    def _send_event_message(self, db: sqlite3.Connection, user: sqlite3.Row, event_id: int) -> None:
        self._require_event_member(db, event_id, user["id"])
        body = self._body()
        text = clean_text(body.get("body"), "message", 2000, allow_newlines=True)
        cursor = db.execute(
            "INSERT INTO event_messages(event_id, sender_id, body, created_at) VALUES (?, ?, ?, ?)",
            (event_id, user["id"], text, now_iso()),
        )
        row = db.execute(
            "SELECT m.*, u.name AS sender_name FROM event_messages m JOIN users u ON u.id = m.sender_id WHERE m.id = ?",
            (cursor.lastrowid,),
        ).fetchone()
        self._json(201, {"message": event_message_dict(row)})

    def _static(self, path: str) -> None:
        requested = unquote(path)
        if requested == "/":
            requested = "/index.html"
        parts = Path(requested.lstrip("/")).parts
        if not parts or any(part.startswith(".") or part == "data" for part in parts):
            raise ApiError(404, "Not found.")
        target = (ROOT / requested.lstrip("/")).resolve()
        if (
            not target.is_relative_to(ROOT)
            or target.suffix.lower() not in STATIC_SUFFIXES
            or (target.suffix.lower() == ".json" and target.name != "clubs.json")
            or not target.is_file()
        ):
            raise ApiError(404, "Not found.")
        content = target.read_bytes()
        content_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if target.suffix.lower() in {".html", ".css", ".js", ".json", ".svg"}:
            content_type += "; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(content)


def main() -> None:
    parser = argparse.ArgumentParser(description="Campus Connect demo server")
    parser.add_argument("--host", default="127.0.0.1", help="Interface to listen on (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8766, help="Port to listen on (default: 8766)")
    parser.add_argument("--db", type=Path, default=ROOT / "data" / "campus.db", help="SQLite database path")
    args = parser.parse_args()
    check_verification_configuration(args.host)
    init_db(args.db)
    server = ThreadingHTTPServer((args.host, args.port), CampusHandler)
    server.daemon_threads = True
    server.db_path = args.db
    print(f"Campus Connect is running at http://{args.host}:{server.server_address[1]}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
