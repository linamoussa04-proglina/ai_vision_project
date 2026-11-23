from sqlalchemy import (
    Boolean, CheckConstraint, Column, DateTime, Float, ForeignKey, Index, Integer,
    JSON, String, Text, UniqueConstraint,
)
from sqlalchemy.orm import relationship
from datetime import datetime
from database import Base

class User(Base):
    __tablename__ = "users"
    id = Column(String, primary_key=True, index=True)
    username = Column(String, unique=True, index=True)
    hashed_password = Column(String)
    role = Column(String, default="camera_user") # camera_user, family_member
    created_at = Column(DateTime, default=datetime.utcnow)

class CameraSession(Base):
    __tablename__ = "camera_sessions"
    id = Column(String, primary_key=True, index=True)
    user_id = Column(String, ForeignKey("users.id"))
    status = Column(String, default="active")
    livekit_room_name = Column(String)
    started_at = Column(DateTime, default=datetime.utcnow)
    ended_at = Column(DateTime, nullable=True)
    
    frames = relationship("Frame", back_populates="session")

class Frame(Base):
    __tablename__ = "frames"
    __table_args__ = (Index("ix_frames_session_id_captured_at", "session_id", "captured_at"),)
    id = Column(String, primary_key=True, index=True)
    session_id = Column(String, ForeignKey("camera_sessions.id"))
    captured_at = Column(DateTime, default=datetime.utcnow)
    image_path = Column(String) # Local file path
    ocr_text = Column(Text, nullable=True)
    width = Column(Integer, nullable=True)
    height = Column(Integer, nullable=True)
    expires_at = Column(DateTime(timezone=True), nullable=True)
    
    session = relationship("CameraSession", back_populates="frames")


class FrameText(Base):
    __tablename__ = "frame_text"
    __table_args__ = (
        # SQLite's INTEGER affinity can still store fractional values.
        CheckConstraint(
            "detection_index >= 0 AND detection_index = CAST(detection_index AS INTEGER)",
            name="ck_frame_text_detection_index",
        ),
        CheckConstraint("confidence >= 0 AND confidence <= 1", name="ck_frame_text_confidence"),
    )

    frame_id = Column(String, ForeignKey("frames.id", ondelete="CASCADE"), primary_key=True)
    detection_index = Column(Integer, primary_key=True)
    text = Column(Text, nullable=False)
    confidence = Column(Float, nullable=False)
    bounding_box = Column(JSON(none_as_null=True), nullable=False)  # Four [x, y] pixel coordinates.
    language = Column(String(16), nullable=True)


class FrameObject(Base):
    __tablename__ = "frame_objects"
    __table_args__ = (
        # SQLite's INTEGER affinity can still store fractional values.
        CheckConstraint(
            "detection_index >= 0 AND detection_index = CAST(detection_index AS INTEGER)",
            name="ck_frame_objects_detection_index",
        ),
        CheckConstraint("confidence >= 0 AND confidence <= 1", name="ck_frame_objects_confidence"),
        CheckConstraint("length(trim(label)) > 0", name="ck_frame_objects_label"),
        CheckConstraint("length(trim(detector)) > 0", name="ck_frame_objects_detector"),
    )

    frame_id = Column(String, ForeignKey("frames.id", ondelete="CASCADE"), primary_key=True)
    detection_index = Column(Integer, primary_key=True)
    label = Column(Text, nullable=False)
    confidence = Column(Float, nullable=False)
    bounding_box = Column(JSON(none_as_null=True), nullable=False)  # [x1, y1, x2, y2] in pixels.
    detector = Column(String(32), nullable=False)


class FamilyLink(Base):
    __tablename__ = "family_links"
    __table_args__ = (UniqueConstraint("camera_user_id", "family_user_id"),)
    id = Column(String, primary_key=True)
    camera_user_id = Column(String, ForeignKey("users.id"), nullable=False)
    family_user_id = Column(String, ForeignKey("users.id"), nullable=False)
    status = Column(String, nullable=False, default="pending")
    updated_at = Column(DateTime, default=datetime.utcnow, nullable=False)

class ViewerGrant(Base):
    __tablename__ = "viewer_grants"
    id = Column(String, primary_key=True)
    session_id = Column(String, ForeignKey("camera_sessions.id"), nullable=False)
    user_id = Column(String, ForeignKey("users.id"), nullable=False)
    identity = Column(String, unique=True, nullable=False)
    revoked = Column(Boolean, default=False, nullable=False)
