"""Trip persistence service — save/load trips from SQLite."""

from datetime import datetime

from sqlalchemy import desc, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Trip, TripVersion

class TripThreadConflict(Exception):
    """The thread ID is already assigned to a trip."""


class TripRevisionConflict(Exception):
    """The trip status or version changed before the decision could be saved."""


class TripDraftExists(Exception):
    """该账号已有待确认草稿，且本次没有同意替换。"""

    def __init__(self, draft: dict):
        super().__init__("account already has an active draft")
        self.draft = draft


class TripDraftConflict(Exception):
    """要替换的草稿在写入前已经变化。"""

    def __init__(self, draft: dict | None):
        super().__init__("active draft changed")
        self.draft = draft


DRAFT = "draft"
COMPLETED = "completed"
ARCHIVED = "archived"


def draft_summary(trip: dict) -> dict:
    """给前端做「已有待确认草稿」提示的摘要。"""
    return {
        "id": trip["id"],
        "version": trip["version"],
        "title": trip["title"],
        "destination": trip["destination"],
        "updated_at": trip["updated_at"],
    }


async def find_active_draft(db: AsyncSession, user_id: str) -> dict | None:
    """本人当前唯一的活动草稿。"""
    trip = await db.scalar(
        select(Trip)
        .where(Trip.user_id == user_id, Trip.status == DRAFT)
        .order_by(desc(Trip.updated_at), desc(Trip.id))
    )
    return _trip_to_dict(trip) if trip else None


def _matches_replacement(active: dict | None, draft_id: str | None, version: int | None) -> bool:
    return (active is not None and active["id"] == draft_id
            and type(version) is int and active["version"] == version)


async def draft_precondition(
    db: AsyncSession, user_id: str,
    replace_draft_id: str | None, replace_draft_version: int | None,
) -> dict | None:
    """在开始前检查活动草稿与替换同意是否一致。"""
    active = await find_active_draft(db, user_id)
    if replace_draft_id is None and replace_draft_version is None:
        if active is None:
            return None
        return {
            "code": "draft_exists",
            "message": "已有待确认草稿《" + (active["title"] or "未命名") + "》，新草稿生成成功后将归档。",
            "draft": draft_summary(active),
        }
    if not _matches_replacement(active, replace_draft_id, replace_draft_version):
        return {
            "code": "draft_changed",
            "message": ("待确认草稿已经变化，请重新查看后再开始。" if active is not None
                        else "原草稿已不在待确认状态，请重新点击开始规划。"),
            "draft": draft_summary(active) if active is not None else None,
        }
    return None


async def save_trip(
    db: AsyncSession,
    thread_id: str,
    trip_data: dict,
    user_id: str,
    *,
    status: str = "completed",
    replace_draft_id: str | None = None,
    replace_draft_version: int | None = None,
) -> Trip:
    """Create or update a trip record.

    新建草稿时按账号收口：已有活动草稿必须带显式同意（ID + 版本），
    并在同一事务里把它转成 archived；没有同意或版本变化直接抛错。
    """
    # Check if trip already exists for this thread_id
    result = await db.execute(
        select(Trip).where(Trip.thread_id == thread_id)
    )
    existing = result.scalar_one_or_none()
    if existing is not None and (existing.user_id != user_id or status == "draft"):
        raise TripThreadConflict

    itinerary = trip_data.get("itinerary", trip_data)
    travel_request = trip_data.get("travel_request", {})

    if existing:
        await _write_revision(db, existing, itinerary, "重新保存行程", travel_request=travel_request)
        return existing

    if status == DRAFT:
        active = await find_active_draft(db, user_id)
        if replace_draft_id is None and replace_draft_version is None:
            if active is not None:
                raise TripDraftExists(active)
        else:
            if not _matches_replacement(active, replace_draft_id, replace_draft_version):
                raise TripDraftConflict(active)
            archived = await db.execute(
                update(Trip)
                .where(Trip.id == active["id"], Trip.user_id == user_id,
                       Trip.status == DRAFT, Trip.version == active["version"])
                .values(status=ARCHIVED, updated_at=datetime.utcnow())
            )
            if archived.rowcount != 1:
                raise TripDraftConflict(active)

    itinerary = {**itinerary, "version": 1}
    trip = Trip(
        thread_id=thread_id,
        user_id=user_id,
        title=itinerary.get("title", ""),
        destination=itinerary.get("destination", ""),
        duration_days=itinerary.get("duration_days", 0),
        budget_total=itinerary.get("total_budget_estimate_cny", 0.0),
        itinerary=itinerary,
        travel_request=travel_request,
        version=1,
        status=status,
    )
    db.add(trip)
    await db.flush()

    db.add(TripVersion(
        trip_id=trip.id,
        version=1,
        itinerary=itinerary,
        description="初次生成",
    ))
    await db.flush()

    return trip


async def _next_version(db: AsyncSession, trip_id: str, current: int) -> int:
    highest = await db.scalar(
        select(func.max(TripVersion.version)).where(TripVersion.trip_id == trip_id)
    )
    return max(current, highest or 0) + 1


async def _write_revision(
    db: AsyncSession, trip: Trip, itinerary: dict, description: str, **extra: dict,
) -> None:
    current = trip.version or 0
    version = await _next_version(db, trip.id, current)
    itinerary = {**itinerary, "version": version}
    result = await db.execute(
        update(Trip)
        .where(Trip.id == trip.id, Trip.version == trip.version)
        .values(
            version=version,
            itinerary=itinerary,
            title=itinerary.get("title", trip.title),
            destination=itinerary.get("destination", trip.destination),
            duration_days=itinerary.get("duration_days", trip.duration_days),
            budget_total=itinerary.get("total_budget_estimate_cny", trip.budget_total),
            updated_at=datetime.utcnow(),
            **extra,
        )
    )
    if result.rowcount != 1:
        raise TripRevisionConflict
    db.add(TripVersion(trip_id=trip.id, version=version, itinerary=itinerary, description=description))
    await db.flush()
    await db.refresh(trip)


async def _find_owned_trip(db: AsyncSession, trip_id: str, user_id: str) -> Trip | None:
    result = await db.execute(select(Trip).where(Trip.id == trip_id, Trip.user_id == user_id))
    return result.scalar_one_or_none()


async def get_trip(db: AsyncSession, trip_id: str, *, user_id: str) -> dict | None:
    """Load a single trip by ID."""
    trip = await _find_owned_trip(db, trip_id, user_id)
    if not trip:
        return None
    return _trip_to_dict(trip)


async def get_trip_by_thread(db: AsyncSession, thread_id: str, *, user_id: str) -> dict | None:
    trip = await db.scalar(select(Trip).where(Trip.thread_id == thread_id, Trip.user_id == user_id))
    return _trip_to_dict(trip) if trip else None


async def apply_draft_decision(
    db: AsyncSession, trip_id: str, user_id: str, version: int, itinerary: dict | None = None
) -> tuple[dict, bool]:
    """Atomically confirm the reviewed version or replace it with an adjusted draft."""
    now = datetime.utcnow()
    if itinerary is None:
        # Confirming records which version the tourist approved; later edits and
        # rollbacks never touch it (the UPDATE below only matches drafts).
        values = {"status": "completed", "updated_at": now, "confirmed_version": version}
    else:
        next_version = await _next_version(db, trip_id, version)
        itinerary = {**itinerary, "version": next_version}
        values = {
            "version": next_version,
            "itinerary": itinerary,
            "budget_total": itinerary["total_budget_estimate_cny"],
            "updated_at": now,
        }

    result = await db.execute(
        update(Trip)
        .where(Trip.id == trip_id, Trip.user_id == user_id, Trip.status == "draft",
               Trip.version == version)
        .values(**values)
    )
    updated = result.rowcount == 1
    trip = await get_trip(db, trip_id, user_id=user_id)
    if not updated:
        if itinerary is None and trip and trip["status"] == "completed" and trip["version"] == version:
            return trip, False
        raise TripRevisionConflict
    if itinerary is not None:
        db.add(TripVersion(
            trip_id=trip_id, version=next_version, itinerary=itinerary, description="AI 调整"
        ))
    return trip, itinerary is None


LIST_ALL = "all"
LIST_ACTIVE = "active"


def _list_filter(query, user_id: str, status: str | None):
    """列表与计数共用同一套归属与状态过滤，避免口径漂移。"""
    query = query.where(Trip.user_id == user_id)
    if status in (None, "", LIST_ACTIVE):
        return query.where(Trip.status != ARCHIVED)
    if status == LIST_ALL:
        return query
    return query.where(Trip.status == status)


async def list_trips(
    db: AsyncSession,
    user_id: str,
    limit: int = 20,
    offset: int = 0,
    status: str | None = None,
) -> list[dict]:
    """List trips for a user, newest first, stable id as tie-breaker."""
    result = await db.execute(
        _list_filter(select(Trip), user_id, status)
        .order_by(desc(Trip.updated_at), desc(Trip.id))
        .offset(max(0, offset))
        .limit(max(0, limit))
    )
    return [_trip_to_dict(t) for t in result.scalars().all()]


async def count_trips(db: AsyncSession, user_id: str, status: str | None = None) -> int:
    """真实总数：与列表使用同一过滤条件。"""
    return int(await db.scalar(_list_filter(select(func.count(Trip.id)), user_id, status)) or 0)


async def get_trip_versions(
    db: AsyncSession, trip_id: str, *, user_id: str
) -> list[dict] | None:
    """List all versions of a trip."""
    if await _find_owned_trip(db, trip_id, user_id) is None:
        return None
    result = await db.execute(
        select(TripVersion)
        .where(TripVersion.trip_id == trip_id)
        .order_by(desc(TripVersion.version))
    )
    versions = result.scalars().all()
    return [
        {
            "id": v.id,
            "version": v.version,
            "description": v.description,
            "created_at": v.created_at.isoformat() if v.created_at else "",
        }
        for v in versions
    ]


async def rollback_trip(
    db: AsyncSession, trip_id: str, version: int, *, user_id: str
) -> dict | None:
    """Rollback trip to a specific version."""
    trip = await _find_owned_trip(db, trip_id, user_id)
    if trip is None:
        return None
    if trip.status != COMPLETED:
        raise TripRevisionConflict

    # Find the version
    result = await db.execute(
        select(TripVersion)
        .where(TripVersion.trip_id == trip_id, TripVersion.version == version)
    )
    ver = result.scalar_one_or_none()
    if not ver:
        return None

    await _write_revision(db, trip, ver.itinerary, f"回滚到版本 {version}")
    return _trip_to_dict(trip)


async def update_trip(
    db: AsyncSession, trip_id: str, itinerary: dict, *, user_id: str
) -> dict | None:
    """Save edited itinerary as a new version."""
    trip = await _find_owned_trip(db, trip_id, user_id)
    if not trip:
        return None
    if trip.status != COMPLETED:
        raise TripRevisionConflict

    await _write_revision(db, trip, itinerary, "手动编辑")
    return _trip_to_dict(trip)


def _trip_to_dict(trip: Trip) -> dict:
    return {
        "id": trip.id,
        "user_id": trip.user_id,
        "thread_id": trip.thread_id,
        "title": trip.title,
        "destination": trip.destination,
        "duration_days": trip.duration_days,
        "budget_total": trip.budget_total,
        "status": trip.status,
        "archived": trip.status == ARCHIVED,
        "archived": trip.status == ARCHIVED,
        "travel_request": trip.travel_request,
        "itinerary": trip.itinerary,
        "version": trip.version,
        "confirmed_version": trip.confirmed_version,
        "created_at": trip.created_at.isoformat() if trip.created_at else "",
        "updated_at": trip.updated_at.isoformat() if trip.updated_at else "",
    }
