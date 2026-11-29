"""上线前收口：每位游客最多一份待确认草稿，并为旧库补唯一索引。"""

from sqlalchemy import inspect, select, text, update
from sqlalchemy.engine import Connection

from app.db.models import Trip


def ensure_single_active_draft(conn: Connection) -> None:
    """把存量多草稿按账号收口成一份，再建部分唯一索引；可重复执行。"""
    table = Trip.__table__
    index = next(i for i in table.indexes if i.name == "uq_trips_active_draft_per_user")
    existing = {item["name"] for item in inspect(conn).get_indexes(table.name)}
    if index.name in existing:
        return
    if conn.dialect.name == "postgresql":
        conn.execute(text("LOCK TABLE trips IN SHARE ROW EXCLUSIVE MODE"))
        existing = {item["name"] for item in inspect(conn).get_indexes(table.name)}
        if index.name in existing:
            return

    rows = conn.execute(
        select(table.c.id, table.c.user_id)
        .where(table.c.status == "draft")
        .order_by(table.c.user_id, table.c.updated_at.desc().nulls_last(), table.c.id.desc())
    ).mappings().all()

    seen: set[str] = set()
    archived: list[str] = []
    for row in rows:
        if row["user_id"] in seen:
            archived.append(row["id"])
        else:
            seen.add(row["user_id"])

    for trip_id in archived:
        conn.execute(update(table).where(table.c.id == trip_id).values(status="archived"))

    index.create(conn)
