"""Offline checks for the public OneIllinois club catalog."""

from __future__ import annotations

import json
import unittest
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse


CATALOG_PATH = Path(__file__).resolve().parent / "clubs.json"


class ClubCatalogTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
        cls.clubs = cls.catalog["clubs"]

    def test_catalog_covers_recorded_directory_total(self):
        self.assertIsInstance(self.catalog["source"], str)
        self.assertTrue(self.catalog["source"].strip())
        self.assertEqual(
            self.catalog["source_url"],
            "https://one.illinois.edu/club_signup?view=all",
        )
        self.assertEqual(self.catalog["browse_url"], "https://one.illinois.edu/club_signup")
        self.assertIsInstance(self.catalog["total_listed"], int)
        self.assertGreaterEqual(self.catalog["total_listed"], 1000)
        self.assertEqual(len(self.clubs), self.catalog["total_listed"])

    def test_refresh_timestamp_is_utc(self):
        refreshed = datetime.fromisoformat(self.catalog["updated_at"].replace("Z", "+00:00"))
        self.assertIsNotNone(refreshed.tzinfo)
        self.assertEqual(refreshed.utcoffset().total_seconds(), 0)

    def test_every_club_has_unique_searchable_details_and_an_official_link(self):
        ids = set()
        for position, club in enumerate(self.clubs, 1):
            with self.subTest(position=position, name=club.get("name")):
                self.assertIsInstance(club["id"], int)
                self.assertGreater(club["id"], 0)
                self.assertNotIn(club["id"], ids)
                ids.add(club["id"])

                self.assertIsInstance(club["name"], str)
                self.assertTrue(club["name"].strip())
                self.assertIsInstance(club["description"], str)
                self.assertTrue(club["description"].strip())
                self.assertIsInstance(club["tags"], list)
                self.assertTrue(club["tags"])
                self.assertTrue(all(isinstance(tag, str) and tag.strip() for tag in club["tags"]))

                self.assertIsInstance(club["url"], str)
                parsed = urlparse(club["url"])
                self.assertEqual(parsed.scheme, "https")
                self.assertEqual(parsed.hostname, "one.illinois.edu")
                self.assertIn(club["join_status"], ("open", "closed"))

    def test_common_interests_have_searchable_clubs(self):
        searchable = [
            " ".join([club["name"], club["description"], *club["tags"]]).casefold()
            for club in self.clubs
        ]
        for interest in ("badminton", "photography", "soccer"):
            with self.subTest(interest=interest):
                self.assertTrue(any(interest in text for text in searchable))


if __name__ == "__main__":
    unittest.main()
