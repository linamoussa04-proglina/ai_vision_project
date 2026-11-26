
"""Recover stale AI questions after an interrupted server run."""

import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from database import SessionLocal
from backend.ai.ai_question_store import recover_stale_questions


def main():
    db = SessionLocal()

    try:
        count = recover_stale_questions(
            db,
            max_age_minutes=15,
        )

        print(f"Recovered {count} stale AI questions.")

    finally:
        db.close()


if __name__ == "__main__":
    main()
