from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, declarative_base

import os
import config  # Load backend/.env for direct imports and command-line scripts.

SQLALCHEMY_DATABASE_URL = os.environ["DATABASE_URL"]
engine = create_engine(SQLALCHEMY_DATABASE_URL)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()

# Dependency to get the database session in routes
def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
