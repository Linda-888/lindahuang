"""End-to-end tests for the campus matching API, using only the stdlib."""

from __future__ import annotations

import http.cookiejar
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
import uuid
from contextlib import contextmanager
from pathlib import Path


APP_DIR = Path(__file__).resolve().parent


def isolated_env(*, verification: bool, outbox: Path | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env["CAMPUS_REQUIRE_EMAIL_VERIFICATION"] = "1" if verification else "0"
    env["CAMPUS_SECURE_COOKIE"] = "0"
    env.pop("CAMPUS_RESEND_API_KEY", None)
    env.pop("CAMPUS_FROM_EMAIL", None)
    env.pop("CAMPUS_VERIFICATION_OUTBOX", None)
    if outbox is not None:
        env["CAMPUS_VERIFICATION_OUTBOX"] = str(outbox)
    return env


@contextmanager
def running_server(database: Path, env: dict[str, str]):
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        port = reserved.getsockname()[1]
    base_url = f"http://127.0.0.1:{port}"
    process = subprocess.Popen(
        [
            sys.executable,
            str(APP_DIR / "server.py"),
            "--host", "127.0.0.1", "--port", str(port), "--db", str(database),
        ],
        cwd=APP_DIR,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        for _ in range(100):
            if process.poll() is not None:
                output = process.communicate(timeout=1)[0]
                raise RuntimeError(f"Server exited during startup:\n{output}")
            try:
                status, _ = Browser(base_url).request("GET", "/api/health")
                if status == 200:
                    break
            except (OSError, TimeoutError):
                pass
            time.sleep(0.05)
        else:
            raise RuntimeError("Server did not become healthy within five seconds")
        yield base_url
    finally:
        if process.poll() is None:
            process.terminate()
        try:
            process.communicate(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate(timeout=3)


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
            env=isolated_env(verification=False),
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

    def test_class_demo_sign_in_name_accepts_at_without_domain_dot(self):
        browser = Browser(self.base_url)
        status, registered = browser.request(
            "POST",
            "/api/register",
            {"name": "Alex", "email": "alex@demo", "password": "test-password-123"},
        )
        self.assertEqual(status, 201)
        self.assertEqual(registered["user"]["email"], "alex@demo")

        status, _ = browser.request("POST", "/api/logout")
        self.assertEqual(status, 200)
        fresh_browser = Browser(self.base_url)
        status, signed_in = fresh_browser.request(
            "POST", "/api/login", {"email": "alex@demo", "password": "test-password-123"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(signed_in["user"]["id"], registered["user"]["id"])

        status, invalid_registration = Browser(self.base_url).request(
            "POST",
            "/api/register",
            {"name": "No At", "email": "alexdemo", "password": "test-password-123"},
        )
        self.assertEqual(status, 400, invalid_registration)
        status, invalid_login = Browser(self.base_url).request(
            "POST", "/api/login", {"email": "alexdemo", "password": "test-password-123"}
        )
        self.assertEqual(status, 400, invalid_login)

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

    def test_connected_students_can_propose_and_accept_another_activity(self):
        alex, alex_account = self.new_account("Alex")
        sam, sam_account = self.new_account("Sam")
        outsider, _ = self.new_account("Taylor")
        for browser, start, end in (
            (alex, "09:00", "11:00"),
            (sam, "10:00", "12:00"),
        ):
            status, _ = browser.request(
                "PATCH",
                "/api/profile",
                {
                    "hobbies": [],
                    "activities": ["pickleball"],
                    "availability": [{"day": "Wednesday", "start": start, "end": end}],
                },
            )
            self.assertEqual(status, 200)

        status, invited = alex.request(
            "POST",
            "/api/invitations",
            {
                "to_user_id": sam_account["id"],
                "activity": "pickleball",
                "day": "Wednesday",
                "start": "10:00",
                "end": "11:00",
            },
        )
        self.assertEqual(status, 201)
        status, accepted = sam.request(
            "POST", f"/api/invitations/{invited['invitation']['id']}/respond", {"accept": True}
        )
        self.assertEqual(status, 200)
        conversation_id = accepted["conversation"]["id"]

        status, proposed = alex.request(
            "POST",
            f"/api/conversations/{conversation_id}/plans",
            {"activity": "Pickleball", "day": "Wednesday", "start": "10:00", "end": "11:00"},
        )
        self.assertEqual(status, 201)
        plan = proposed["plan"]
        self.assertEqual(plan["conversation_id"], conversation_id)
        self.assertEqual(plan["from_user_id"], alex_account["id"])
        self.assertEqual(plan["to_user_id"], sam_account["id"])
        self.assertEqual(plan["status"], "pending")

        status, sender_conversations = alex.request("GET", "/api/conversations")
        self.assertEqual(status, 200)
        self.assertEqual(sender_conversations["pending_plan_count"], 0)
        status, recipient_conversations = sam.request("GET", "/api/conversations")
        self.assertEqual(status, 200)
        self.assertEqual(recipient_conversations["pending_plan_count"], 1)
        status, listed = sam.request("GET", f"/api/conversations/{conversation_id}/plans")
        self.assertEqual(status, 200)
        self.assertTrue(any(item["id"] == plan["id"] for item in listed["plans"]))

        status, denied = alex.request("POST", f"/api/plans/{plan['id']}/respond", {"accept": True})
        self.assertIn(status, (403, 404), denied)
        status, denied = outsider.request("POST", f"/api/plans/{plan['id']}/respond", {"accept": True})
        self.assertIn(status, (403, 404), denied)

        status, response = sam.request("POST", f"/api/plans/{plan['id']}/respond", {"accept": True})
        self.assertEqual(status, 200)
        self.assertEqual(response["plan"]["status"], "accepted")
        status, updated = alex.request("GET", f"/api/conversations/{conversation_id}/plans")
        self.assertEqual(status, 200)
        self.assertEqual(updated["plans"][0]["status"], "accepted")
        status, recipient_conversations = sam.request("GET", "/api/conversations")
        self.assertEqual(status, 200)
        self.assertEqual(recipient_conversations["pending_plan_count"], 0)

    def test_mutual_event_connection_can_plan_again(self):
        alex, alex_account = self.new_account("Alex")
        sam, sam_account = self.new_account("Sam")
        for browser, start, end in (
            (alex, "14:00", "16:00"),
            (sam, "15:00", "17:00"),
        ):
            status, _ = browser.request(
                "PATCH",
                "/api/profile",
                {
                    "hobbies": ["photowalk"],
                    "activities": [],
                    "availability": [{"day": "Saturday", "start": start, "end": end}],
                },
            )
            self.assertEqual(status, 200)

        status, created = alex.request("POST", "/api/events", {"name": "Photo walk"})
        self.assertEqual(status, 201)
        event_id = created["event"]["id"]
        status, _ = sam.request("POST", "/api/events/join", {"code": created["event"]["code"]})
        self.assertIn(status, (200, 201))
        status, first_choice = alex.request(
            "POST", f"/api/events/{event_id}/meet-again", {"to_user_id": sam_account["id"]}
        )
        self.assertEqual(status, 200)
        self.assertEqual(first_choice["status"], "waiting")
        status, mutual = sam.request(
            "POST", f"/api/events/{event_id}/meet-again", {"to_user_id": alex_account["id"]}
        )
        self.assertEqual(status, 200)
        conversation_id = mutual["connection"]["conversation_id"]
        self.assertTrue(conversation_id.startswith("meet-"))

        status, proposed = sam.request(
            "POST",
            f"/api/conversations/{conversation_id}/plans",
            {"activity": "photowalk", "day": "Saturday", "start": "15:00", "end": "16:00"},
        )
        self.assertEqual(status, 201)
        self.assertEqual(proposed["plan"]["conversation_id"], conversation_id)
        self.assertEqual(proposed["plan"]["status"], "pending")
        status, alerts = alex.request("GET", "/api/conversations")
        self.assertEqual(status, 200)
        self.assertEqual(alerts["pending_plan_count"], 1)
        status, response = alex.request(
            "POST", f"/api/plans/{proposed['plan']['id']}/respond", {"accept": True}
        )
        self.assertEqual(status, 200)
        self.assertEqual(response["plan"]["status"], "accepted")

    def test_event_members_share_group_chat_and_outsiders_cannot_access_it(self):
        creator, creator_account = self.new_account("Nora")
        joiner, joiner_account = self.new_account("Leo")
        outsider, _ = self.new_account("Taylor")

        status, created = creator.request("POST", "/api/events", {"name": "Campus chess night"})
        self.assertEqual(status, 201)
        event_id = created["event"]["id"]
        conversation_id = f"event-{event_id}"

        status, creator_chats = creator.request("GET", "/api/conversations")
        self.assertEqual(status, 200)
        self.assertTrue(any(chat["id"] == conversation_id for chat in creator_chats["conversations"]))

        status, joined = joiner.request("POST", "/api/events/join", {"code": created["event"]["code"]})
        self.assertIn(status, (200, 201))
        self.assertEqual(joined["event"]["id"], event_id)
        for browser in (creator, joiner):
            status, listed = browser.request("GET", "/api/conversations")
            self.assertEqual(status, 200)
            group = next(chat for chat in listed["conversations"] if chat["id"] == conversation_id)
            self.assertEqual(group["source"], "event_group")
            self.assertEqual(group["event_name"], "Campus chess night")
            self.assertEqual(group["member_count"], 2)

        status, outsider_chats = outsider.request("GET", "/api/conversations")
        self.assertEqual(status, 200)
        self.assertFalse(any(chat["id"] == conversation_id for chat in outsider_chats["conversations"]))

        status, sent = creator.request(
            "POST", f"/api/conversations/{conversation_id}/messages", {"body": "Meet by the library?"}
        )
        self.assertEqual(status, 201)
        self.assertEqual(sent["message"]["conversation_id"], conversation_id)
        self.assertEqual(sent["message"]["sender_id"], creator_account["id"])
        self.assertEqual(sent["message"]["sender_name"], "Nora")

        status, received = joiner.request("GET", f"/api/conversations/{conversation_id}/messages")
        self.assertEqual(status, 200)
        self.assertEqual(received["messages"][-1]["body"], "Meet by the library?")
        self.assertEqual(received["messages"][-1]["sender_name"], "Nora")

        status, replied = joiner.request(
            "POST", f"/api/conversations/{conversation_id}/messages", {"body": "I can be there at six."}
        )
        self.assertEqual(status, 201)
        self.assertEqual(replied["message"]["sender_id"], joiner_account["id"])
        status, thread = creator.request("GET", f"/api/conversations/{conversation_id}/messages")
        self.assertEqual(status, 200)
        self.assertEqual([message["sender_name"] for message in thread["messages"]], ["Nora", "Leo"])

        status, denied = outsider.request("GET", f"/api/conversations/{conversation_id}/messages")
        self.assertIn(status, (403, 404), denied)
        status, denied = outsider.request(
            "POST", f"/api/conversations/{conversation_id}/messages", {"body": "Let me in"}
        )
        self.assertIn(status, (403, 404), denied)


class EmailVerificationAPITest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary_directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temporary_directory.cleanup)
        root = Path(cls.temporary_directory.name)
        cls.outbox = root / "verification-outbox.jsonl"
        cls.server_context = running_server(
            root / "verified.sqlite3",
            isolated_env(verification=True, outbox=cls.outbox),
        )
        cls.base_url = cls.server_context.__enter__()
        cls.addClassCleanup(lambda: cls.server_context.__exit__(None, None, None))

    def codes_for(self, email: str, outbox: Path | None = None) -> list[str]:
        path = outbox or self.outbox
        for _ in range(20):
            if path.exists():
                rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
                codes = [str(row["code"]) for row in rows if row.get("to") == email]
                if codes:
                    return codes
            time.sleep(0.05)
        self.fail(f"No verification code in the isolated outbox for {email}")

    def test_new_account_needs_email_code_before_login(self):
        browser = Browser(self.base_url)
        email = f"campus-qa-{uuid.uuid4().hex}@gmail.com"
        status, config = browser.request("GET", "/api/config")
        self.assertEqual(status, 200)
        self.assertTrue(config["email_verification_required"])

        status, registered = browser.request(
            "POST",
            "/api/register",
            {"name": "Email QA", "email": email, "password": "test-password-123"},
        )
        self.assertEqual(status, 202, registered)
        self.assertTrue(registered["verification_required"])
        self.assertEqual(registered["email"], email)
        status, _ = browser.request("GET", "/api/me")
        self.assertEqual(status, 401)

        before_resend = self.codes_for(email)
        status, _ = browser.request("POST", "/api/resend-verification", {"email": email})
        self.assertIn(status, (200, 429))
        self.assertEqual(self.codes_for(email), before_resend)

        status, blocked_login = browser.request(
            "POST", "/api/login", {"email": email, "password": "test-password-123"}
        )
        self.assertEqual(status, 403, blocked_login)
        self.assertTrue(blocked_login["verification_required"])
        status, _ = browser.request("GET", "/api/me")
        self.assertEqual(status, 401)

        code = self.codes_for(email)[-1]
        self.assertRegex(code, r"^[0-9]{6}$")
        wrong_code = "000000" if code != "000000" else "999999"
        status, rejected = browser.request(
            "POST", "/api/verify-email", {"email": email, "code": wrong_code}
        )
        self.assertIn(status, (400, 401, 403), rejected)
        status, verified = browser.request(
            "POST", "/api/verify-email", {"email": email, "code": code}
        )
        self.assertEqual(status, 200, verified)
        self.assertEqual(verified["user"]["email"], email)
        status, me = browser.request("GET", "/api/me")
        self.assertEqual(status, 200)
        self.assertEqual(me["user"]["id"], verified["user"]["id"])

        fresh = Browser(self.base_url)
        status, signed_in = fresh.request(
            "POST", "/api/login", {"email": email, "password": "test-password-123"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(signed_in["user"]["id"], verified["user"]["id"])

        status, invalid = Browser(self.base_url).request(
            "POST",
            "/api/register",
            {"name": "Demo ID", "email": "alex@demo", "password": "test-password-123"},
        )
        self.assertEqual(status, 400, invalid)

    def test_wrong_code_attempt_limit_keeps_account_unverified(self):
        browser = Browser(self.base_url)
        email = f"attempts-qa-{uuid.uuid4().hex}@gmail.com"
        status, _ = browser.request(
            "POST", "/api/register",
            {"name": "Attempt QA", "email": email, "password": "test-password-123"},
        )
        self.assertEqual(status, 202)
        code = self.codes_for(email)[-1]
        wrong_code = "000000" if code != "000000" else "999999"
        for _ in range(5):
            status, _ = browser.request(
                "POST", "/api/verify-email", {"email": email, "code": wrong_code}
            )
            self.assertEqual(status, 400)
        status, limited = browser.request(
            "POST", "/api/verify-email", {"email": email, "code": code}
        )
        self.assertEqual(status, 429, limited)
        status, _ = browser.request("GET", "/api/me")
        self.assertEqual(status, 401)

    def test_strict_mode_requires_delivery_configuration(self):
        with tempfile.TemporaryDirectory() as folder:
            result = subprocess.run(
                [
                    sys.executable, str(APP_DIR / "server.py"),
                    "--host", "127.0.0.1", "--port", "0",
                    "--db", str(Path(folder) / "missing-sender.sqlite3"),
                ],
                cwd=APP_DIR,
                env=isolated_env(verification=True),
                capture_output=True,
                text=True,
                timeout=3,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("CAMPUS_RESEND_API_KEY", result.stderr + result.stdout)

    def test_failed_outbox_delivery_rolls_back_registration(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            database_path = root / "mail-failure.sqlite3"
            unusable_outbox = root / "outbox-directory"
            unusable_outbox.mkdir()
            email = f"mail-failure-qa-{uuid.uuid4().hex}@gmail.com"
            registration = {
                "name": "Mail Failure QA", "email": email, "password": "test-password-123",
            }
            with running_server(
                database_path,
                isolated_env(verification=True, outbox=unusable_outbox),
            ) as failed_url:
                status, failed = Browser(failed_url).request("POST", "/api/register", registration)
                self.assertEqual(status, 503, failed)

            with running_server(
                database_path,
                isolated_env(verification=True, outbox=root / "working-outbox.jsonl"),
            ) as recovered_url:
                status, registered = Browser(recovered_url).request("POST", "/api/register", registration)
                self.assertEqual(status, 202, registered)
                self.assertEqual(registered["email"], email)

    def test_legacy_session_and_code_alone_cannot_claim_account(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            database_path = root / "legacy.sqlite3"
            outbox_path = root / "legacy-outbox.jsonl"
            email = f"legacy-qa-{uuid.uuid4().hex}@gmail.com"
            legacy_browser = None
            with running_server(database_path, isolated_env(verification=False)) as demo_url:
                legacy_browser = Browser(demo_url)
                status, _ = legacy_browser.request(
                    "POST",
                    "/api/register",
                    {"name": "Legacy QA", "email": email, "password": "test-password-123"},
                )
                self.assertEqual(status, 201)
                status, _ = legacy_browser.request("GET", "/api/me")
                self.assertEqual(status, 200)

            with running_server(
                database_path,
                isolated_env(verification=True, outbox=outbox_path),
            ) as verified_url:
                legacy_browser.base_url = verified_url
                status, _ = legacy_browser.request("GET", "/api/me")
                self.assertEqual(status, 401)

                status, blocked_login = legacy_browser.request(
                    "POST", "/api/login", {"email": email, "password": "test-password-123"}
                )
                self.assertEqual(status, 403, blocked_login)
                self.assertTrue(blocked_login["verification_required"])
                code = self.codes_for(email, outbox_path)[-1]

                attacker = Browser(verified_url)
                status, denied = attacker.request(
                    "POST", "/api/verify-email", {"email": email, "code": code}
                )
                self.assertIn(status, (400, 401, 403), denied)
                status, _ = attacker.request("GET", "/api/me")
                self.assertEqual(status, 401)

                status, verified = legacy_browser.request(
                    "POST", "/api/verify-email", {"email": email, "code": code}
                )
                self.assertEqual(status, 200, verified)
                status, me = legacy_browser.request("GET", "/api/me")
                self.assertEqual(status, 200)
                self.assertEqual(me["user"]["email"], email)


if __name__ == "__main__":
    unittest.main()
