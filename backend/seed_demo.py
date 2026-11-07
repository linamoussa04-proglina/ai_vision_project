"""Controlled local account creation. Never creates approved sharing links."""
import getpass
import os
import uuid
from database import SessionLocal
import models
import auth

def seed():
    with SessionLocal() as db:
        for prefix, role in (("CAMERA", "camera_user"), ("FAMILY", "family_member")):
            username = os.getenv(f"DEMO_{prefix}_USERNAME") or input(f"{role} username: ").strip()
            password = os.getenv(f"DEMO_{prefix}_PASSWORD") or getpass.getpass(f"{role} password: ")
            if not username or len(password) < 8:
                raise SystemExit("Username and password of at least 8 characters required")
            if db.query(models.User).filter_by(username=username).first():
                raise SystemExit("Account already exists; no existing account was changed")
            db.add(models.User(id="user_" + uuid.uuid4().hex, username=username,
                               hashed_password=auth.get_password_hash(password), role=role))
        db.commit()
    print("Two accounts created; sharing remains off until camera-user approval")

if __name__ == "__main__":
    seed()
