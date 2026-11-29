"""SQLAlchemy ORM models for trip persistence."""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import CheckConstraint, Column, String, Integer, Float, DateTime, Index, JSON, Text, text, text
from sqlalchemy.dialects.sqlite import JSON as SQLiteJSON

from app.db.database import Base


def _gen_id() -> str:
    return str(uuid.uuid4())


class UserRole(StrEnum):
    TOURIST = "tourist"
    OPERATOR = "operator"


USER_ROLE_CHECK = "role IN ('tourist', 'operator')"


class User(Base):
    __tablename__ = "users"
    __table_args__ = (CheckConstraint(USER_ROLE_CHECK, name="ck_users_role"),)

    id = Column(String(36), primary_key=True, default=_gen_id)
    username = Column(String(50), unique=True, nullable=False, index=True)
    email = Column(String(100), unique=True, nullable=False)
    password_hash = Column(String(255), nullable=False)
    role = Column(String(20), nullable=False, default=UserRole.TOURIST, server_default=UserRole.TOURIST)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class Trip(Base):
    __tablename__ = "trips"
    __table_args__ = (
        Index("ix_trips_user_status_updated", "user_id", "status", "updated_at"),
        # 每位游客最多一份待确认草稿；已确认行程与归档草稿不限数量。
        Index(
            "uq_trips_active_draft_per_user", "user_id", unique=True,
            sqlite_where=text("status = 'draft'"),
            postgresql_where=text("status = 'draft'"),
        ),
    )

    id = Column(String(36), primary_key=True, default=_gen_id)
    user_id = Column(String(36), default="anonymous")
    thread_id = Column(String(100), unique=True, nullable=False)
    title = Column(String(200), default="")
    destination = Column(String(100), default="")
    duration_days = Column(Integer, default=0)
    budget_total = Column(Float, default=0.0)
    status = Column(String(20), default="draft")  # draft | completed | archived（归档只读） | archived（归档只读）
    travel_request = Column(JSON, default=dict)
    itinerary = Column(JSON, default=dict)
    version = Column(Integer, default=1)
    confirmed_version = Column(Integer, nullable=True)  # version the tourist confirmed
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class TripVersion(Base):
    __tablename__ = "trip_versions"
    __table_args__ = (Index("uq_trip_versions_trip_id_version", "trip_id", "version", unique=True),)

    id = Column(String(36), primary_key=True, default=_gen_id)
    trip_id = Column(String(36), nullable=False)
    version = Column(Integer, nullable=False)
    itinerary = Column(JSON, default=dict)
    description = Column(String(500), default="")
    created_at = Column(DateTime, default=datetime.utcnow)


class UserProfile(Base):
    __tablename__ = "user_profiles"

    user_id = Column(String(36), primary_key=True, default=lambda: "anonymous")
    interest_tags = Column(JSON, default=list)          # ["自然风光", "美食"]
    pace_preference = Column(String(20), default="moderate")
    preferred_hotel_stars = Column(Integer, default=4)
    cuisine_preferences = Column(JSON, default=list)    # ["川菜", "粤菜"]
    dietary_restrictions = Column(JSON, default=list)   # ["素食"]
    avg_budget_per_day_cny = Column(Float, default=0.0)
    frequent_destinations = Column(JSON, default=list)  # [{"city": "成都", "count": 3}]
    feedback_scores = Column(JSON, default=list)        # [4.0, 5.0, ...]
    travel_count = Column(Integer, default=0)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
