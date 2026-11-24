
"""Initialize the AI question table for local development only."""

from database import engine
from ai_question_store import AIQuestionBase


if __name__ == "__main__":
    AIQuestionBase.metadata.create_all(bind=engine)
    print("AI question table is ready.")
