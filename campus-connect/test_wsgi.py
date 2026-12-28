"""Exercise the WSGI entry point without opening a network port."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from wsgiref.util import setup_testing_defaults
from wsgiref.validate import validator


class WSGITest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary_directory = tempfile.TemporaryDirectory()
        os.environ["CAMPUS_DB_PATH"] = str(
            Path(cls.temporary_directory.name) / "test.sqlite3"
        )
        source = Path(os.environ.get("CAMPUS_SOURCE_DIR", Path(__file__).parent))
        sys.path.insert(0, str(source))
        spec = importlib.util.spec_from_file_location(
            "together_wsgi_test_module", Path(__file__).with_name("wsgi.py")
        )
        cls.wsgi = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.wsgi)

    @classmethod
    def tearDownClass(cls):
        cls.temporary_directory.cleanup()

    def request(self, method, path, payload=None, cookie=None, origin=None):
        data = b"" if payload is None else json.dumps(payload).encode("utf-8")
        environ = {
            "REQUEST_METHOD": method,
            "PATH_INFO": path,
            "QUERY_STRING": "",
            "HTTP_HOST": "together.pythonanywhere.com",
            "SERVER_NAME": "together.pythonanywhere.com",
            "SERVER_PORT": "443",
            "wsgi.url_scheme": "https",
            "wsgi.input": io.BytesIO(data),
        }
        if payload is not None:
            environ["CONTENT_TYPE"] = "application/json"
            environ["CONTENT_LENGTH"] = str(len(data))
        if cookie:
            environ["HTTP_COOKIE"] = cookie
        if origin:
            environ["HTTP_ORIGIN"] = origin
        response = {}

        def start_response(status, headers):
            response["status"] = int(status.split(" ", 1)[0])
            response["headers"] = dict(headers)

        response["body"] = b"".join(self.wsgi.application(environ, start_response))
        content_type = response["headers"].get("Content-Type", "")
        if content_type.startswith("application/json"):
            response["json"] = json.loads(response["body"])
        return response

    def register(self, name):
        response = self.request(
            "POST",
            "/api/register",
            {
                "name": name,
                "email": f"{name.lower()}-{uuid.uuid4().hex}@example.test",
                "password": "test-password-123",
            },
        )
        self.assertEqual(response["status"], 201, response)
        set_cookie = response["headers"]["Set-Cookie"]
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("SameSite=Lax", set_cookie)
        self.assertIn("Secure", set_cookie)
        cookie = set_cookie.split(";", 1)[0]
        return cookie, response["json"]["user"]

    def test_public_routes_and_private_routes(self):
        health = self.request("GET", "/api/health")
        self.assertEqual(health["status"], 200)
        self.assertEqual(health["json"], {"ok": True})
        page = self.request("GET", "/")
        self.assertEqual(page["status"], 200)
        self.assertIn(b"<html", page["body"].lower())
        clubs = self.request("GET", "/clubs.json")
        self.assertEqual(clubs["status"], 200)
        self.assertGreater(len(clubs["body"]), 1_000_000)
        self.assertEqual(self.request("GET", "/.git/config")["status"], 404)
        for path in (
            "/api/me",
            "/api/match",
            "/api/events",
            "/api/invitations",
            "/api/conversations",
        ):
            with self.subTest(path=path):
                self.assertEqual(self.request("GET", path)["status"], 401)

    def test_wsgi_response_contract(self):
        environ = {}
        setup_testing_defaults(environ)
        environ["PATH_INFO"] = "/api/health"
        environ["QUERY_STRING"] = ""
        environ["HTTP_HOST"] = "together.pythonanywhere.com"
        environ["wsgi.input"] = io.BytesIO()
        response = {}

        def start_response(status, headers, exc_info=None):
            response["status"] = status
            response["headers"] = dict(headers)
            return lambda content: None

        result = validator(self.wsgi.application)(environ, start_response)
        try:
            body = b"".join(result)
        finally:
            result.close()
        self.assertEqual(response["status"], "200 OK")
        self.assertEqual(json.loads(body), {"ok": True})
        self.assertEqual(response["headers"]["Content-Length"], str(len(body)))

    def test_sessions_and_origin_check(self):
        cookie, user = self.register("Avery")
        self.assertEqual(self.request("GET", "/api/me", cookie=cookie)["json"]["user"]["id"], user["id"])
        raw_cookie = self.request(
            "POST",
            "/api/login",
            {"email": f"unused-{uuid.uuid4().hex}@example.test", "password": "wrong"},
        )
        self.assertEqual(raw_cookie["status"], 401)
        response = self.request(
            "POST", "/api/logout", {}, cookie=cookie, origin="https://evil.example"
        )
        self.assertEqual(response["status"], 403)
        self.assertEqual(self.request("GET", "/api/me", cookie=cookie)["status"], 200)
        response = self.request(
            "POST", "/api/logout", {}, cookie=cookie,
            origin="https://together.pythonanywhere.com",
        )
        self.assertEqual(response["status"], 200)
        self.assertEqual(self.request("GET", "/api/me", cookie=cookie)["status"], 401)

    def test_match_chat_event_and_meet_again(self):
        first_cookie, first = self.register("Alex")
        second_cookie, second = self.register("Sam")
        for cookie, start, end in (
            (first_cookie, "16:00", "18:00"),
            (second_cookie, "17:00", "19:00"),
        ):
            response = self.request(
                "PATCH", "/api/profile",
                {
                    "hobbies": ["ceramics"],
                    "activities": ["badminton"],
                    "availability": [{"day": "Friday", "start": start, "end": end}],
                },
                cookie=cookie,
            )
            self.assertEqual(response["status"], 200, response)
        match = self.request("GET", "/api/match", cookie=first_cookie)
        self.assertEqual(match["status"], 200)
        self.assertEqual(match["json"]["match"]["id"], second["id"])
        invitation = self.request(
            "POST", "/api/invitations",
            {
                "to_user_id": second["id"], "activity": "badminton",
                "day": "Friday", "start": "17:00", "end": "18:00", "message": "Play?",
            }, cookie=first_cookie,
        )
        self.assertEqual(invitation["status"], 201, invitation)
        invitation_id = invitation["json"]["invitation"]["id"]
        accepted = self.request(
            "POST", f"/api/invitations/{invitation_id}/respond",
            {"accept": True}, cookie=second_cookie,
        )
        self.assertEqual(accepted["status"], 200, accepted)
        conversation_id = accepted["json"]["conversation"]["id"]
        message = self.request(
            "POST", f"/api/conversations/{conversation_id}/messages",
            {"body": "See you there"}, cookie=first_cookie,
        )
        self.assertEqual(message["status"], 201, message)
        inbox = self.request(
            "GET", f"/api/conversations/{conversation_id}/messages", cookie=second_cookie
        )
        self.assertEqual(inbox["json"]["messages"][-1]["body"], "See you there")

        event = self.request("POST", "/api/events", {"name": "Badminton night"}, cookie=first_cookie)
        self.assertEqual(event["status"], 201, event)
        event_id = event["json"]["event"]["id"]
        code = event["json"]["event"]["code"]
        joined = self.request("POST", "/api/events/join", {"code": code}, cookie=second_cookie)
        self.assertEqual(joined["status"], 200, joined)
        group = self.request(
            "POST", f"/api/conversations/event-{event_id}/messages",
            {"body": "Meet by the gym"}, cookie=first_cookie,
        )
        self.assertEqual(group["status"], 201, group)
        group_inbox = self.request(
            "GET", f"/api/conversations/event-{event_id}/messages", cookie=second_cookie
        )
        self.assertEqual(group_inbox["json"]["messages"][-1]["body"], "Meet by the gym")
        waiting = self.request(
            "POST", f"/api/events/{event_id}/meet-again",
            {"to_user_id": second["id"]}, cookie=first_cookie,
        )
        self.assertEqual(waiting["json"]["status"], "waiting")
        private = self.request("GET", "/api/meet-again", cookie=second_cookie)
        self.assertEqual(private["json"]["connections"], [])
        mutual = self.request(
            "POST", f"/api/events/{event_id}/meet-again",
            {"to_user_id": first["id"]}, cookie=second_cookie,
        )
        self.assertEqual(mutual["json"]["status"], "mutual")


if __name__ == "__main__":
    unittest.main()
