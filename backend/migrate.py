"""Explicit versioned schema setup; run before starting the API. No startup DDL."""
import sys
from functools import partial
from pathlib import Path

from sqlalchemy import DateTime, inspect, text
if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.ai.ai_question_store import AIQuestion
from database import engine
import models


def create_tables(connection, tables):
    for table in tables:
        table.create(connection, checkfirst=True)


def add_frame_metadata(connection):
    existing_columns = {column["name"] for column in inspect(connection).get_columns("frames")}
    expires_at_type = DateTime(timezone=True).compile(dialect=connection.dialect)
    for name, column_type in (("width", "INTEGER"), ("height", "INTEGER"), ("expires_at", expires_at_type)):
        if name not in existing_columns:
            connection.execute(text(f"ALTER TABLE frames ADD COLUMN {name} {column_type}"))

    connection.execute(text(
        "CREATE INDEX IF NOT EXISTS ix_frames_session_id_captured_at "
        "ON frames (session_id, captured_at)"
    ))


REVISIONS = [
    ("001_existing_baseline", partial(create_tables, tables=(
        models.User.__table__, models.CameraSession.__table__, models.Frame.__table__,
    ))),
    ("002_family_consent", partial(create_tables, tables=(
        models.FamilyLink.__table__, models.ViewerGrant.__table__,
    ))),
    ("003_frame_metadata", add_frame_metadata),
    ("004_frame_text", partial(create_tables, tables=(models.FrameText.__table__,))),
    ("005_frame_objects", partial(create_tables, tables=(models.FrameObject.__table__,))),
    ("006_ai_questions", partial(create_tables, tables=(AIQuestion.__table__,))),
]

def upgrade(target_engine=engine):
    with target_engine.begin() as connection:
        connection.execute(text("CREATE TABLE IF NOT EXISTS schema_revisions (version VARCHAR(80) PRIMARY KEY)"))
        applied = set(connection.execute(text("SELECT version FROM schema_revisions")).scalars())
        for version, apply_revision in REVISIONS:
            if version in applied:
                continue
            apply_revision(connection)
            connection.execute(text("INSERT INTO schema_revisions (version) VALUES (:version)"), {"version": version})

if __name__ == "__main__":
    upgrade()
    print("Database migrations applied")
