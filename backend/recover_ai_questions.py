
"""Recover stale AI questions after an interrupted server run."""

from database import SessionLocal
from ai_question_store import recover_stale_questions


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
