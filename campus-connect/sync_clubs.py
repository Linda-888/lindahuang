#!/usr/bin/env python3
"""Refresh Together's club catalog from the public OneIllinois directory.

The ``view=all`` directory includes groups whose membership is closed. This
script only reads public listings. It preserves the existing hand-curated
interest tags for any group that still appears in the official directory.

Run ``python3 sync_clubs.py`` to fetch the directory, or pass ``--html-file``
to parse a saved public directory response without a network request.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import html
import json
from pathlib import Path
import re
import ssl
from urllib.parse import quote_plus, urljoin, urlparse
from urllib.request import Request, urlopen


DIRECTORY_URL = "https://one.illinois.edu/club_signup?view=all"
BROWSE_URL = "https://one.illinois.edu/club_signup"
ITEM_START = '<li class="list-group-item" style="padding: 20px 15px;">'
ITEM_RE = re.compile(re.escape(ITEM_START))
ID_RE = re.compile(r'\bid="cb_club_(\d+)"')
NAME_RE = re.compile(r'<legend>\s*<span class="sr-only">(.*?)</span>', re.I | re.S)
TITLE_RE = re.compile(r'<h2\s+class="media-heading header-cg--h4"[^>]*>(.*?)</h2>', re.I | re.S)
HREF_RE = re.compile(r'<a\b[^>]*\bhref\s*=\s*(["\'])(.*?)\1', re.I | re.S)
CLASS_RE = re.compile(r'<p\s+class="h5 media-heading grey-element"[^>]*>(.*?)</p>', re.I | re.S)
SCRIPT_RE = re.compile(r'<(script|style)\b[^>]*>.*?</\1\s*>', re.I | re.S)
TAG_RE = re.compile(r'<[^>]+>')
SPACE_RE = re.compile(r'\s+')


def clean_html(fragment: str) -> str:
    fragment = SCRIPT_RE.sub(" ", fragment)
    fragment = re.sub(r'<br\s*/?>', " ", fragment, flags=re.I)
    fragment = TAG_RE.sub(" ", fragment)
    return SPACE_RE.sub(" ", html.unescape(fragment)).strip()


def official_url(name: str, title_html: str) -> str:
    """Use a direct OneIllinois page when listed, else an exact-name search."""
    link = HREF_RE.search(title_html)
    if link:
        candidate = urljoin(BROWSE_URL, html.unescape(link.group(2)).strip())
        parsed = urlparse(candidate)
        if parsed.scheme == "https" and parsed.hostname == "one.illinois.edu" and parsed.path not in ("", "/"):
            return candidate
    return f"{BROWSE_URL}?search={quote_plus(name)}"


def parse_groups(page: str, curated: dict[str, dict]) -> list[dict]:
    positions = [match.start() for match in ITEM_RE.finditer(page)]
    if len(positions) < 1000:
        raise ValueError(f"Incomplete OneIllinois response: found {len(positions)} group rows")

    clubs: list[dict] = []
    seen_ids: set[int] = set()
    for index, start in enumerate(positions):
        end = positions[index + 1] if index + 1 < len(positions) else len(page)
        block = page[start:end]
        id_match = ID_RE.search(block)
        name_match = NAME_RE.search(block)
        if not id_match or not name_match:
            raise ValueError(f"Missing group ID or name at row {index + 1}")
        group_id = int(id_match.group(1))
        name = clean_html(name_match.group(1))
        if group_id in seen_ids or not name:
            raise ValueError(f"Duplicate ID or blank name at row {index + 1}: {group_id}")
        seen_ids.add(group_id)

        title_match = TITLE_RE.search(block)
        title_html = title_match.group(1) if title_match else ""
        class_match = CLASS_RE.search(block)
        classification = clean_html(class_match.group(1)) if class_match else ""
        class_parts = re.split(r'\s+-\s+', classification, maxsplit=1)
        group_type = class_parts[0].strip() if class_parts else ""
        categories = [part.strip() for part in class_parts[1].split(",") if part.strip()] if len(class_parts) > 1 else []

        mission_match = re.search(
            rf'<p\b[^>]*\bid="club_{group_id}"[^>]*>(.*?)</p>', block, re.I | re.S
        )
        mission = clean_html(mission_match.group(1)) if mission_match else ""
        mission = re.sub(r'^Mission\s*', "", mission, flags=re.I)
        previous = curated.get(name.casefold(), {})
        description = mission[:1200].strip() or previous.get("description", "") or f"Learn about {name} on OneIllinois."

        # Tags from the old official categories should expire when the source
        # changes. Retain only tags that were added to the previous listing
        # beyond its recorded categories or group type.
        previous_official = {
            part.strip().casefold()
            for part in [*previous.get("categories", []), previous.get("group_type", "")]
            if isinstance(part, str) and part.strip()
        }
        curated_tags = [
            tag for tag in previous.get("tags", [])
            if isinstance(tag, str) and tag.strip() and tag.strip().casefold() not in previous_official
        ]
        tags = list(dict.fromkeys(
            part.strip().casefold() for part in [*categories, *curated_tags]
            if isinstance(part, str) and part.strip()
        ))
        if not tags and group_type:
            tags = [group_type.casefold()]

        # The membership control precedes the title block in each group row.
        title_offset = block.find('<div class="listing-element__title-block')
        status_area = block[:title_offset] if title_offset >= 0 else block[:1200]
        join_status = "closed" if re.search(r'membership is closed|Membership Closed', status_area, re.I) else "open"

        clubs.append({
            "id": group_id,
            "name": name,
            "url": official_url(name, title_html),
            "description": description,
            "tags": tags,
            "group_type": group_type,
            "categories": categories,
            "join_status": join_status,
        })
    return clubs


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--html-file", type=Path, help="Saved public OneIllinois directory HTML")
    parser.add_argument("--output", type=Path, default=Path(__file__).with_name("clubs.json"))
    args = parser.parse_args()

    if args.html_file:
        page = args.html_file.read_text(encoding="utf-8")
    else:
        request = Request(DIRECTORY_URL, headers={"User-Agent": "CampusConnect/1.0 (public directory sync)"})
        # Some macOS Python installers do not include a CA bundle. Use the
        # system bundle when available while keeping certificate verification.
        system_bundle = Path("/etc/ssl/cert.pem")
        context = None
        if not ssl.get_default_verify_paths().cafile and system_bundle.is_file():
            context = ssl.create_default_context(cafile=str(system_bundle))
        with urlopen(request, timeout=45, context=context) as response:
            page = response.read().decode("utf-8")

    existing = json.loads(args.output.read_text(encoding="utf-8")) if args.output.exists() else {"clubs": []}
    curated = {club["name"].casefold(): club for club in existing.get("clubs", []) if isinstance(club, dict) and club.get("name")}
    clubs = parse_groups(page, curated)
    catalog = {
        "browse_url": BROWSE_URL,
        "source": "OneIllinois public group directory",
        "source_url": DIRECTORY_URL,
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "total_listed": len(clubs),
        "clubs": clubs,
    }
    args.output.write_text(json.dumps(catalog, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    open_count = sum(club["join_status"] == "open" for club in clubs)
    print(f"Saved {len(clubs)} groups ({open_count} open, {len(clubs) - open_count} closed) to {args.output}")


if __name__ == "__main__":
    main()
