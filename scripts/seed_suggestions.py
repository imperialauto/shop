"""Add a batch of suggestions from a JSON file to the Suggestions page.

Usage: PYTHONPATH=. python scripts/seed_suggestions.py path/to/suggestions.json

The file is a list of {"title", "why", "effort", "area", "came_from"}. Ideas already on the list
(passed ones included) are skipped, so running it twice adds nothing. Uses DATABASE_URL like the
app does; run it against a test copy unless the owner has said yes.
"""
import json
import sys

from app import suggestions
from app.database import SessionLocal


def main(path: str) -> None:
    with open(path) as fh:
        items = json.load(fh)
    added = skipped = 0
    with SessionLocal() as db:
        for item in items:
            _, created = suggestions.add(db, "seed", item["title"], item["why"], item.get("effort"),
                                         item.get("area"), item.get("came_from"))
            added += created
            skipped += not created
    print(f"Added {added}, already there {skipped}.")


if __name__ == "__main__":
    main(sys.argv[1])
