"""Explicit versioned schema setup; run before starting the API. No startup DDL."""
from sqlalchemy import text
from database import engine
import models

REVISIONS = [
    ("001_existing_baseline", [models.User.__table__, models.CameraSession.__table__, models.Frame.__table__]),
    ("002_family_consent", [models.FamilyLink.__table__, models.ViewerGrant.__table__]),
]

def upgrade(target_engine=engine):
    with target_engine.begin() as connection:
        connection.execute(text("CREATE TABLE IF NOT EXISTS schema_revisions (version VARCHAR(80) PRIMARY KEY)"))
        applied = set(connection.execute(text("SELECT version FROM schema_revisions")).scalars())
        for version, tables in REVISIONS:
            if version in applied:
                continue
            for table in tables:
                table.create(connection, checkfirst=True)
            connection.execute(text("INSERT INTO schema_revisions (version) VALUES (:version)"), {"version": version})

if __name__ == "__main__":
    upgrade()
    print("Database migrations applied")
