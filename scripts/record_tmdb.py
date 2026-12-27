#!/usr/bin/env python3
"""Record real TMDB responses for the chunk 4 tests.

Run it once from the project folder:

    python3 scripts/record_tmdb.py

It asks for your TMDB key (either the short API Key or the long Read Access
Token), makes the same requests SubFlux makes for a fixed list of titles, and
saves the answers to tests/fixtures/tmdb/recorded.json. The key is never
written to disk. Standard library only, so it runs without installing anything.
"""
from __future__ import annotations

import getpass
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API = "https://api.themoviedb.org/3"
OUT = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "tmdb" / "recorded.json"
DETAILS_APPEND = "alternative_titles,keywords,external_ids"
MAX_DETAILS_PER_SEARCH = 8

# Title and year as guessit reads them from a release folder name.
TITLES: list[tuple[str, int | None]] = [
    ("Costa Brava Lebanon", 2021),   # punctuation differs from TMDB
    ("Cloud", 2024),                 # common title, year decides
    ("Blaze", 2022),                 # several films called Blaze
    ("Ástin sem eftir er", 2025),    # non-ASCII original title
    ("Berdreymi", 2022),             # original title, English title differs
    ("Flow", 2024),                  # animation
    ("Dogtooth", 2009),              # Greek original language
    ("Kynodontas", 2009),            # same film by its Greek title
    ("The General", 1926),           # silent film
    ("Les enfants vont bien", 2025), # example from the spec
    ("Hamlet", None),                # no year: many matches
    ("Zzqx Nonexistent Film", 2023), # no match
]


def auth(key: str) -> tuple[dict, dict]:
    """Long Read Access Tokens go in a header, short API keys in the URL."""
    if key.startswith("eyJ"):
        return {"Authorization": f"Bearer {key}"}, {}
    return {}, {"api_key": key}


def request_key(path: str, params: dict) -> str:
    """How a request is filed in recorded.json (same as tests use)."""
    query = urllib.parse.urlencode(sorted(params.items()))
    return f"GET {path}?{query}" if query else f"GET {path}"


def get(key: str, path: str, params: dict) -> tuple[int, object]:
    headers, extra = auth(key)
    headers["Accept"] = "application/json"
    url = f"{API}{path}?{urllib.parse.urlencode({**params, **extra})}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.load(resp)
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.load(e)
        except ValueError:
            return e.code, None
    finally:
        time.sleep(0.15)  # stay far below TMDB's rate limit


def main() -> int:
    key = getpass.getpass("Paste your TMDB key (hidden), then press Enter: ").strip()
    if not key:
        print("No key given. Nothing recorded.")
        return 1

    recorded: dict[str, dict] = {}

    def record(path: str, params: dict, use_key: str = key) -> tuple[int, object]:
        status, body = get(use_key, path, params)
        recorded[request_key(path, params)] = {"status": status, "body": body}
        return status, body

    status, _ = record("/authentication", {})
    if status != 200:
        print(f"TMDB rejected the key (HTTP {status}). Check it and try again.")
        return 1
    # A rejected key, for the "key revoked" test.
    status, body = get("0" * 32, "/authentication", {})
    recorded["GET /authentication?<invalid key>"] = {"status": status, "body": body}

    for title, year in TITLES:
        print(f"Recording {title} {year or ''}".rstrip())
        searches = []
        base = {"query": title, "include_adult": "false", "language": "en-US"}
        if year:
            searches.append(record("/search/movie", {**base, "year": str(year)}))
        searches.append(record("/search/movie", base))
        ids: list[int] = []
        for status, body in searches:
            if status == 200 and isinstance(body, dict):
                for result in body.get("results", [])[:MAX_DETAILS_PER_SEARCH]:
                    if result["id"] not in ids:
                        ids.append(result["id"])
        for movie_id in ids:
            record(f"/movie/{movie_id}", {"append_to_response": DETAILS_APPEND, "language": "en-US"})

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(recorded, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(f"Done: {len(recorded)} responses saved to {OUT.relative_to(Path.cwd()) if OUT.is_relative_to(Path.cwd()) else OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
