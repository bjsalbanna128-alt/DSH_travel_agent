"""每位游客最多一份待确认草稿：替换同意、归档只读、归档排除与存量收口。"""

import asyncio
from datetime import datetime, timedelta
from secrets import token_hex

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.pool import NullPool

from app.api import deps, routes, sse
from app.config import settings
from app.db import database
from app.db.draft_migration import ensure_single_active_draft
from app.db.models import Trip, User
from app.main import app
from app.services.auth_service import create_access_token
from app.services import trip_store
from app.services.trip_store import (
    TripDraftConflict,
    TripDraftExists,
    TripRevisionConflict,
    apply_draft_decision,
    list_trips,
    rollback_trip,
    save_trip,
    update_trip,
)

TRIPS = "/api/v1/trips"
OWNER = "draft-owner"
OTHER = "other-tourist"


def auth(user: str = OWNER) -> dict:
    return {"Authorization": f"Bearer {create_access_token(user)}"}


def itinerary(title: str) -> dict:
    return {
        "title": title, "destination": "成都", "duration_days": 3,
        "total_budget_estimate_cny": 2000.0, "day_plans": [],
    }


async def seed_users(sessions, *names: str) -> None:
    async with sessions.begin() as db:
        db.add_all([
            User(id=name, username=name, email=f"{name}@example.com",
                 password_hash="unused", role="tourist")
            for name in names
        ])


async def new_draft(sessions, thread: str, user: str = OWNER, title: str = "成都3日", **consent):
    async with sessions.begin() as db:
        trip = await save_trip(
            db, thread,
            {"itinerary": itinerary(title), "travel_request": {"destination": "成都", "days": 3}},
            user, status="draft", **consent,
        )
        return trip.id, trip.version


async def active_drafts(sessions, user: str = OWNER) -> int:
    async with sessions() as db:
        return int(await db.scalar(
            select(func.count(Trip.id)).where(Trip.user_id == user, Trip.status == "draft")
        ) or 0)


async def run_migration(sessions) -> None:
    """在测试库里执行一次上线迁移（可重复执行）。"""
    async with sessions() as db:
        conn = await db.connection()
        await conn.run_sync(ensure_single_active_draft)
        await db.commit()


async def status_of(sessions, trip_id: str) -> str:
    async with sessions() as db:
        return await db.scalar(select(Trip.status).where(Trip.id == trip_id))


async def check_first_draft_needs_no_consent(sessions, client):
    await seed_users(sessions, OWNER)
    trip_id, version = await new_draft(sessions, "t-first")
    assert (await status_of(sessions, trip_id)) == "draft"
    assert version == 1
    assert (await active_drafts(sessions)) == 1


async def check_second_draft_requires_consent(sessions, client):
    await seed_users(sessions, OWNER)
    first, _ = await new_draft(sessions, "t-a")
    with pytest.raises(TripDraftExists) as caught:
        await new_draft(sessions, "t-b", title="成都4日")
    assert caught.value.draft["id"] == first
    assert (await status_of(sessions, first)) == "draft"
    assert (await active_drafts(sessions)) == 1


async def check_stale_consent_is_rejected(sessions, client):
    await seed_users(sessions, OWNER)
    first, version = await new_draft(sessions, "t-a")
    with pytest.raises(TripDraftConflict):
        await new_draft(sessions, "t-b", replace_draft_id=first, replace_draft_version=version + 1)
    assert (await status_of(sessions, first)) == "draft"
    assert (await active_drafts(sessions)) == 1


async def check_consent_archives_and_replaces(sessions, client):
    await seed_users(sessions, OWNER)
    first, version = await new_draft(sessions, "t-a", title="旧草稿")
    second, _ = await new_draft(
        sessions, "t-b", title="新草稿",
        replace_draft_id=first, replace_draft_version=version,
    )
    assert (await status_of(sessions, first)) == "archived"
    assert (await status_of(sessions, second)) == "draft"
    assert (await active_drafts(sessions)) == 1

    # 归档保留原链接与内容，只是只读
    detail = client.get(f"{TRIPS}/{first}", headers=auth()).json()
    assert detail["status"] == "archived" and detail["archived"] is True
    assert detail["itinerary"]["title"] == "旧草稿"
    assert detail["version"] == version

    # 归档后不能再确认、编辑或回滚
    with pytest.raises(TripRevisionConflict):
        async with sessions.begin() as db:
            await apply_draft_decision(db, first, OWNER, version, None)
    with pytest.raises(TripRevisionConflict):
        async with sessions.begin() as db:
            await update_trip(db, first, itinerary("改"), user_id=OWNER)
    with pytest.raises(TripRevisionConflict):
        async with sessions.begin() as db:
            await rollback_trip(db, first, 1, user_id=OWNER)
    blocked = client.post(
        f"{TRIPS}/{first}/decision",
        json={"action": "approve", "version": version, "feedback": ""},
        headers=auth(),
    )
    assert blocked.status_code == 409, blocked.text


async def check_list_excludes_archived(sessions, client):
    await seed_users(sessions, OWNER)
    first, version = await new_draft(sessions, "t-a", title="旧草稿")
    second, _ = await new_draft(
        sessions, "t-b", title="新草稿", replace_draft_id=first, replace_draft_version=version,
    )
    async with sessions.begin() as db:
        done = await save_trip(db, "t-done", {"itinerary": itinerary("已确认")}, OWNER, status="completed")

    listing = client.get(TRIPS, params={"limit": 10}, headers=auth()).json()
    ids = [item["id"] for item in listing["trips"]]
    assert first not in ids and second in ids and done.id in ids
    assert listing["total"] == 2, listing
    assert listing["limit"] == 10 and listing["offset"] == 0

    with_archived = client.get(TRIPS, params={"status": "all"}, headers=auth()).json()
    assert first in [item["id"] for item in with_archived["trips"]]
    assert with_archived["total"] == 3

    only_draft = client.get(TRIPS, params={"status": "draft"}, headers=auth()).json()
    assert [item["id"] for item in only_draft["trips"]] == [second]
    assert only_draft["total"] == 1


async def check_pagination_is_stable(sessions, client):
    await seed_users(sessions, OWNER, OTHER)
    await new_draft(sessions, "t-draft", title="待确认")
    async with sessions.begin() as db:
        for index in range(3):
            await save_trip(db, f"t-ok-{index}", {"itinerary": itinerary(f"确认{index}")},
                            OWNER, status="completed")

    page1 = client.get(TRIPS, params={"limit": 2, "offset": 0}, headers=auth()).json()
    page2 = client.get(TRIPS, params={"limit": 2, "offset": 2}, headers=auth()).json()
    assert page1["total"] == page2["total"] == 4
    assert len(page1["trips"]) == 2 and len(page2["trips"]) == 2
    assert not ({item["id"] for item in page1["trips"]} & {item["id"] for item in page2["trips"]})

    # 其他账号看不到别人的草稿
    other = client.get(TRIPS, headers=auth(OTHER)).json()
    assert other["total"] == 0 and other["trips"] == []


async def check_migration_collapses_legacy_drafts(sessions, client):
    await seed_users(sessions, OWNER, OTHER)
    now = datetime.utcnow()
    async with sessions.begin() as db:
        # 直接写库，模拟约束上线前的存量多草稿
        await db.execute(text("DROP INDEX uq_trips_active_draft_per_user"))
        db.add_all([
            Trip(id="legacy-1", user_id=OWNER, thread_id="legacy-t1", title="旧1",
                 status="draft", version=1, itinerary=itinerary("旧1"),
                 created_at=now - timedelta(days=2), updated_at=now - timedelta(days=2)),
            Trip(id="legacy-2", user_id=OWNER, thread_id="legacy-t2", title="旧2",
                 status="draft", version=1, itinerary=itinerary("旧2"),
                 created_at=now - timedelta(days=1), updated_at=now - timedelta(days=1)),
            Trip(id="legacy-3", user_id=OTHER, thread_id="legacy-t3", title="别家",
                 status="draft", version=1, itinerary=itinerary("别家"),
                 created_at=now, updated_at=now),
        ])

    await run_migration(sessions)
    assert (await status_of(sessions, "legacy-2")) == "draft", "最近更新的一份保留为活动草稿"
    assert (await status_of(sessions, "legacy-1")) == "archived"
    assert (await status_of(sessions, "legacy-3")) == "draft"
    assert (await active_drafts(sessions)) == 1

    # 可重复执行
    await run_migration(sessions)
    assert (await status_of(sessions, "legacy-2")) == "draft"
    assert (await active_drafts(sessions)) == 1


async def check_stream_rejects_without_consent(sessions, client):
    await seed_users(sessions, OWNER)
    first, version = await new_draft(sessions, "t-a", title="旧草稿")

    # 没有同意：发起前就被 409 拦下（不会跑模型）
    blocked = client.post(f"{TRIPS}/stream", json={"query": "我想去成都", "thread_id": "t-new"}, headers=auth())
    assert blocked.status_code == 409, blocked.text
    detail = blocked.json()["detail"]
    assert detail["code"] == "draft_exists"
    assert detail["draft"]["id"] == first and detail["draft"]["version"] == version

    # 版本过期：同样拒绝
    stale = client.post(
        f"{TRIPS}/stream",
        json={"query": "我想去成都", "thread_id": "t-new-2",
              "replace_draft_id": first, "replace_draft_version": version + 3},
        headers=auth(),
    )
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "draft_changed"
    assert (await status_of(sessions, first)) == "draft"

    async with sessions.begin() as db:
        await apply_draft_decision(db, first, OWNER, version)
    closed = client.post(
        f"{TRIPS}/stream",
        json={"query": "我想去成都", "thread_id": "t-new-3",
              "replace_draft_id": first, "replace_draft_version": version},
        headers=auth(),
    )
    assert closed.status_code == 409, closed.text
    assert closed.json()["detail"]["code"] == "draft_changed"
    assert closed.json()["detail"]["draft"] is None
    with pytest.raises(TripDraftConflict):
        await new_draft(sessions, "t-new-3", replace_draft_id=first, replace_draft_version=version)
    assert (await status_of(sessions, first)) == "completed"
    assert (await active_drafts(sessions)) == 0


SCENARIOS = [
    check_first_draft_needs_no_consent,
    check_second_draft_requires_consent,
    check_stale_consent_is_rejected,
    check_consent_archives_and_replaces,
    check_list_excludes_archived,
    check_pagination_is_stable,
    check_migration_collapses_legacy_drafts,
    check_stream_rejects_without_consent,
]


@pytest.fixture
def sessions(tmp_path, monkeypatch):
    engine = database.create_db_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'single_draft.db'}", poolclass=NullPool,
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(database, "engine", engine)
    for module in (database, deps, routes, sse):
        monkeypatch.setattr(module, "async_session", factory)
    monkeypatch.setattr(settings, "jwt_secret_key", token_hex(32))
    monkeypatch.setattr(settings, "pii_encryption_key", "unused-in-this-suite")
    asyncio.run(database.init_db())
    yield factory
    asyncio.run(engine.dispose())


@pytest.fixture
def api(sessions):
    client = TestClient(app, raise_server_exceptions=False)
    try:
        yield client
    finally:
        client.close()


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda item: item.__name__.removeprefix("check_"))
def test_single_active_draft(api, sessions, scenario):
    asyncio.run(scenario(sessions, api))
