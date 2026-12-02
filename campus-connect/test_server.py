"""End-to-end tests for the campus matching API, using only the stdlib."""

from __future__ import annotations

import http.cookiejar
import json
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
import uuid
from pathlib import Path


APP_DIR = Path(__file__).resolve().parent


class Browser:
    def __init__(self, base_url: str):
        self.base_url = base_url
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
        )

    def request(self, method: str, path: str, payload: dict | None = None):
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"} if body is not None else {}
        request = urllib.request.Request(
            self.base_url + path, data=body, headers=headers, method=method
        )
        try:
            response = self.opener.open(request, timeout=3)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            raw = response.read()
            result = json.loads(raw.decode("utf-8")) if raw else {}
            return response.status, result


class CampusConnectAPITest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary_directory = tempfile.TemporaryDirectory()
        cls.database = str(Path(cls.temporary_directory.name) / "test.sqlite3")
        with socket.socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            cls.port = reserved.getsockname()[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        cls.server = subprocess.Popen(
            [
                sys.executable,
                str(APP_DIR / "server.py"),
                "--host",
                "127.0.0.1",
                "--port",
                str(cls.port),
                "--db",
                cls.database,
            ],
            cwd=APP_DIR,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        for _ in range(100):
            if cls.server.poll() is not None:
                output = cls.server.communicate(timeout=1)[0]
                raise RuntimeError(f"Server exited during startup:\n{output}")
            try:
                status, _ = Browser(cls.base_url).request("GET", "/api/health")
                if status == 200:
                    break
            except (OSError, TimeoutError):
                pass
            time.sleep(0.05)
        else:
            cls.server.terminate()
            raise RuntimeError("Server did not become healthy within five seconds")

    @classmethod
    def tearDownClass(cls):
        cls.server.terminate()
        try:
            cls.server.communicate(timeout=3)
        except subprocess.TimeoutExpired:
            cls.server.kill()
            cls.server.communicate(timeout=3)
        cls.temporary_directory.cleanup()

    def new_account(self, name: str) -> tuple[Browser, dict]:
        browser = Browser(self.base_url)
        email = f"{name.lower()}-{uuid.uuid4().hex}@example.test"
        status, body = browser.request(
            "POST",
            "/api/register",
            {"name": name, "email": email, "password": "test-password-123"},
        )
        self.assertIn(status, (200, 201), body)
        self.assertEqual(body["user"]["name"], name)
        return browser, {"id": body["user"]["id"], "email": email}

    def test_shared_interests_and_time_lead_to_invite_and_chat(self):
        alex, alex_account = self.new_account("Alex")
        sam, sam_account = self.new_account("Sam")
        outsider, _ = self.new_account("Taylor")

        alex_profile = {
            "hobbies": ["ceramics", "board games"],
            "activities": ["climbing", "tennis"],
            "availability": [{"day": "Friday", "start": "16:00", "end": "18:00"}],
        }
        sam_profile = {
            "hobbies": ["ceramics", "music"],
            "activities": ["climbing"],
            "availability": [{"day": "Friday", "start": "17:00", "end": "19:00"}],
        }
        for browser, profile in ((alex, alex_profile), (sam, sam_profile)):
            status, _ = browser.request("PATCH", "/api/profile", profile)
            self.assertEqual(status, 200)

        status, match_body = alex.request("GET", "/api/match")
        self.assertEqual(status, 200)
        match = match_body["match"]
        self.assertIsNotNone(match)
        self.assertEqual(match["id"], sam_account["id"])
        self.assertIn("climbing", [a.lower() for a in match["shared_activities"]])
        self.assertEqual(match["overlap"], {"day": "Friday", "start": "17:00", "end": "18:00"})

        status, invite_body = alex.request(
            "POST",
            "/api/invitations",
            {
                "to_user_id": sam_account["id"],
                "activity": "climbing",
                "day": "Friday",
                "start": "17:00",
                "end": "18:00",
                "message": "Want to play after class?",
            },
        )
        self.assertIn(status, (200, 201))
        invitation_id = invite_body["invitation"]["id"]

        status, incoming = sam.request("GET", "/api/invitations")
        self.assertEqual(status, 200)
        self.assertTrue(any(item["id"] == invitation_id for item in incoming["incoming"]))

        status, denied = outsider.request(
            "POST", f"/api/invitations/{invitation_id}/respond", {"accept": True}
        )
        self.assertIn(status, (403, 404), denied)

        status, accepted = sam.request(
            "POST", f"/api/invitations/{invitation_id}/respond", {"accept": True}
        )
        self.assertEqual(status, 200)
        self.assertEqual(accepted["invitation"]["status"], "accepted")
        conversation_id = accepted["conversation"]["id"]

        for browser in (alex, sam):
            status, conversations = browser.request("GET", "/api/conversations")
            self.assertEqual(status, 200)
            self.assertTrue(
                any(item["id"] == conversation_id for item in conversations["conversations"])
            )

        status, denied = outsider.request(
            "GET", f"/api/conversations/{conversation_id}/messages"
        )
        self.assertIn(status, (403, 404), denied)

        status, sent = alex.request(
            "POST",
            f"/api/conversations/{conversation_id}/messages",
            {"body": "See you at the rec center!"},
        )
        self.assertIn(status, (200, 201))
        self.assertEqual(sent["message"]["sender_id"], alex_account["id"])

        status, received = sam.request(
            "GET", f"/api/conversations/{conversation_id}/messages"
        )
        self.assertEqual(status, 200)
        self.assertEqual(received["messages"][-1]["body"], "See you at the rec center!")

    def test_no_match_without_shared_availability(self):
        alex, _ = self.new_account("Alex")
        sam, _ = self.new_account("Sam")
        for browser, start, end in (
            (alex, "09:00", "10:00"),
            (sam, "16:00", "17:00"),
        ):
            status, _ = browser.request(
                "PATCH",
                "/api/profile",
                {
                    "hobbies": ["hiking"],
                    "activities": ["badminton"],
                    "availability": [{"day": "Tuesday", "start": start, "end": end}],
                },
            )
            self.assertEqual(status, 200)
        status, result = alex.request("GET", "/api/match")
        self.assertEqual(status, 200)
        self.assertIsNone(result["match"])

    def test_profile_persists_and_private_routes_require_login(self):
        anonymous = Browser(self.base_url)
        status, _ = anonymous.request("GET", "/api/me")
        self.assertEqual(status, 401)

        browser, account = self.new_account("Casey")
        profile = {
            "hobbies": ["photography"],
            "activities": ["walking"],
            "availability": [{"day": "Sunday", "start": "14:00", "end": "16:00"}],
        }
        status, _ = browser.request("PATCH", "/api/profile", profile)
        self.assertEqual(status, 200)

        fresh_browser = Browser(self.base_url)
        status, _ = fresh_browser.request(
            "POST", "/api/login", {"email": account["email"], "password": "test-password-123"}
        )
        self.assertEqual(status, 200)
        status, me = fresh_browser.request("GET", "/api/me")
        self.assertEqual(status, 200)
        self.assertEqual(me["user"]["hobbies"], profile["hobbies"])
        self.assertEqual(me["user"]["availability"], profile["availability"])

    def test_event_meet_again_is_private_until_both_choose(self):
        alex, alex_account = self.new_account("Alex")
        sam, sam_account = self.new_account("Sam")
        outsider, _ = self.new_account("Taylor")

        for browser, start, end in (
            (alex, "16:00", "18:00"),
            (sam, "17:00", "19:00"),
        ):
            status, _ = browser.request(
                "PATCH",
                "/api/profile",
                {
                    "hobbies": ["hiking"],
                    "activities": ["badminton"],
                    "availability": [{"day": "Friday", "start": start, "end": end}],
                },
            )
            self.assertEqual(status, 200)

        status, created = alex.request("POST", "/api/events", {"name": "Friday badminton"})
        self.assertIn(status, (200, 201))
        event_id = created["event"]["id"]
        event_code = created["event"]["code"]
        status, joined = sam.request("POST", "/api/events/join", {"code": event_code})
        self.assertIn(status, (200, 201))
        self.assertEqual(joined["event"]["id"], event_id)

        status, events = sam.request("GET", "/api/events")
        self.assertEqual(status, 200)
        self.assertTrue(any(event["id"] == event_id for event in events["events"]))
        status, details_before = sam.request("GET", f"/api/events/{event_id}")
        self.assertEqual(status, 200)
        alex_before = next(
            attendee for attendee in details_before["attendees"]
            if attendee["id"] == alex_account["id"]
        )
        self.assertFalse(alex_before["selected_by_me"])
        self.assertFalse(alex_before["mutual"])

        status, waiting = alex.request(
            "POST", f"/api/events/{event_id}/meet-again", {"to_user_id": sam_account["id"]}
        )
        self.assertEqual(status, 200)
        self.assertEqual(waiting["status"], "waiting")
        self.assertIsNone(waiting["connection"])

        status, details_after = sam.request("GET", f"/api/events/{event_id}")
        self.assertEqual(status, 200)
        alex_after = next(
            attendee for attendee in details_after["attendees"]
            if attendee["id"] == alex_account["id"]
        )
        self.assertEqual(alex_before, alex_after)
        status, sam_connections = sam.request("GET", "/api/meet-again")
        self.assertEqual(status, 200)
        self.assertEqual(sam_connections["connections"], [])

        status, denied = outsider.request("GET", f"/api/events/{event_id}")
        self.assertIn(status, (403, 404), denied)
        status, denied = outsider.request(
            "POST", f"/api/events/{event_id}/meet-again", {"to_user_id": alex_account["id"]}
        )
        self.assertIn(status, (403, 404), denied)

        status, mutual = sam.request(
            "POST", f"/api/events/{event_id}/meet-again", {"to_user_id": alex_account["id"]}
        )
        self.assertEqual(status, 200)
        self.assertEqual(mutual["status"], "mutual")
        connection = mutual["connection"]
        self.assertIsNotNone(connection)
        self.assertEqual(connection["other_user"]["id"], alex_account["id"])
        self.assertEqual(connection["event"]["id"], event_id)
        self.assertEqual(connection["suggestion"]["activity"], "badminton")
        self.assertEqual(
            connection["suggestion"]["overlap"],
            {"day": "Friday", "start": "17:00", "end": "18:00"},
        )
        conversation_id = connection["conversation_id"]
        self.assertTrue(conversation_id.startswith("meet-"))

        for browser in (alex, sam):
            status, connections = browser.request("GET", "/api/meet-again")
            self.assertEqual(status, 200)
            self.assertTrue(
                any(item["conversation_id"] == conversation_id for item in connections["connections"])
            )
            status, conversations = browser.request("GET", "/api/conversations")
            self.assertEqual(status, 200)
            self.assertTrue(
                any(item["id"] == conversation_id for item in conversations["conversations"])
            )

        status, sent = alex.request(
            "POST", f"/api/conversations/{conversation_id}/messages",
            {"body": "Good meeting you! Want to play again?"},
        )
        self.assertIn(status, (200, 201))
        self.assertEqual(sent["message"]["sender_id"], alex_account["id"])
        status, received = sam.request(
            "GET", f"/api/conversations/{conversation_id}/messages"
        )
        self.assertEqual(status, 200)
        self.assertEqual(received["messages"][-1]["body"], "Good meeting you! Want to play again?")
        status, denied = outsider.request(
            "GET", f"/api/conversations/{conversation_id}/messages"
        )
        self.assertIn(status, (403, 404), denied)


if __name__ == "__main__":
    unittest.main()
