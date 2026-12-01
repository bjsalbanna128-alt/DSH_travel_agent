"""客服中心：已支付订单选择、在线咨询、工单状态分组与关联订单。"""

import asyncio
from datetime import timedelta
from secrets import token_hex

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.pool import NullPool

from app.api import deps, routes, sse, ws
from app.config import settings
from app.db import database
from app.db.models import User
from app.db.order_models import Order
from app.db.support_models import Ticket, utc_now
from app.main import app
from app.services import support_center
from app.services.auth_service import create_access_token
from app.core.exceptions import AgentError

TOURIST = "/api/v1"
GUEST, OTHER, OPERATOR = "guest", "other", "operator"


def auth(account):
    return {"Authorization": f"Bearer {create_access_token(account)}"}


@pytest.fixture
def sessions(tmp_path, monkeypatch):
    engine = database.create_db_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'support-center.db'}", poolclass=NullPool,
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(database, "engine", engine)
    for module in (database, deps, routes, sse, ws):
        monkeypatch.setattr(module, "async_session", factory)
    monkeypatch.setattr(settings, "jwt_secret_key", token_hex(32))
    try:
        yield factory
    finally:
        asyncio.run(engine.dispose())


def make_order(order_id, user_id, *, order_no, fund_status="paid", status="confirmed", minutes_ago=0):
    now = utc_now() - timedelta(minutes=minutes_ago)
    return Order(
        id=order_id, order_no=order_no, user_id=user_id, status=status, fund_status=fund_status,
        contact_name="测试游客", contact_phone="13800000000",
        total_sale_fen=128800, total_cost_fen=90000,
        expires_at=now + timedelta(minutes=15), created_at=now, updated_at=now,
    )


@pytest.fixture
def api(sessions):
    async def initialize():
        await database.init_db()
        async with sessions.begin() as db:
            db.add_all([
                User(id=GUEST, username=GUEST, role="tourist", email="guest@example.test", password_hash="unused"),
                User(id=OTHER, username=OTHER, role="tourist", email="other@example.test", password_hash="unused"),
                User(id=OPERATOR, username=OPERATOR, role="operator", email="op@example.test", password_hash="unused"),
                make_order("order-guest-paid", GUEST, order_no="ZY0001"),
                make_order("order-guest-unpaid", GUEST, order_no="ZY0002", fund_status="unpaid", status="pending_payment"),
                make_order("order-other-paid", OTHER, order_no="ZY0003"),
            ])
            db.add_all([
                Ticket(id="t-new", number="T-NEW", submitter_id=GUEST, category="inquiry",
                       subject="新单", content="内容", status="new", priority="normal", revision=1,
                       created_at=utc_now(), updated_at=utc_now()),
                Ticket(id="t-processing", number="T-PROC", submitter_id=GUEST, category="complaint",
                       subject="处理中", content="内容", status="processing", priority="normal", revision=1,
                       assignee_id=OPERATOR, created_at=utc_now(), updated_at=utc_now()),
                Ticket(id="t-closed", number="T-CLOSED", submitter_id=GUEST, category="suggestion",
                       subject="已办结", content="内容", status="closed", priority="normal", revision=1,
                       assignee_id=OPERATOR, created_at=utc_now(), updated_at=utc_now()),
            ])

    asyncio.run(initialize())
    client = TestClient(app, raise_server_exceptions=False)
    try:
        yield client
    finally:
        client.close()


def checked(response, status=200):
    assert response.status_code == status, response.text
    return response.json()


@pytest.fixture
def assistant(monkeypatch):
    class Stub:
        CHAT_MODEL = "stub"
        mode = "ok"
        calls = []

        def __init__(self, **_):
            pass

        async def chat(self, system_prompt="", user_prompt="", **_):
            Stub.calls.append((system_prompt, user_prompt))
            if Stub.mode == "down":
                raise AgentError("offline")
            return "改期需要提交工单，以处理结果为准。"

    Stub.calls = []
    monkeypatch.setattr(support_center, "DeepSeekProvider", Stub)
    return Stub


def test_support_orders_only_returns_own_paid(api):
    data = checked(api.get(f"{TOURIST}/support/orders", headers=auth(GUEST)))
    assert [item["order_no"] for item in data["items"]] == ["ZY0001"]
    assert data["items"][0]["status_label"] == "已确认"
    assert data["items"][0]["total_yuan"] == 1288.0


def test_assistant_injects_selected_order(api, assistant):
    body = {"message": "我订的酒店能改期吗", "order_id": "order-guest-paid"}
    result = checked(api.post(f"{TOURIST}/support/assistant", headers=auth(GUEST), json=body))
    assert result["degraded"] is False
    assert result["order"]["order_no"] == "ZY0001"
    system_prompt, user_prompt = assistant.calls[-1]
    assert "ZY0001" in system_prompt and "已确认" in system_prompt
    assert "我订的酒店能改期吗" in user_prompt


def test_assistant_rejects_other_or_unpaid_order(api, assistant):
    headers = auth(GUEST)
    assert api.post(f"{TOURIST}/support/assistant", headers=headers,
                    json={"message": "改期", "order_id": "order-other-paid"}).status_code == 404
    assert api.post(f"{TOURIST}/support/assistant", headers=headers,
                    json={"message": "改期", "order_id": "order-guest-unpaid"}).status_code == 404


def test_assistant_degrades_without_model(api, assistant):
    assistant.mode = "down"
    result = checked(api.post(f"{TOURIST}/support/assistant", headers=auth(GUEST),
                              json={"message": "在吗"}))
    assert result["degraded"] is True
    assert result["reply"]
    assert result["order"] is None


def test_ticket_status_group(api):
    headers = auth(GUEST)
    pending = checked(api.get(f"{TOURIST}/tickets?status_group=pending", headers=headers))
    assert {item["id"] for item in pending["items"]} == {"t-new", "t-processing"}
    assert all(item["status_label"] in ("待办理", "处理中") for item in pending["items"])

    closed = checked(api.get(f"{TOURIST}/tickets?status_group=closed", headers=headers))
    assert [item["id"] for item in closed["items"]] == ["t-closed"]
    assert closed["items"][0]["status_label"] == "已办结"

    everything = checked(api.get(f"{TOURIST}/tickets", headers=headers))
    assert everything["total"] == 3


def test_submit_ticket_with_order(api):
    headers = auth(GUEST)
    body = {"category": "inquiry", "subject": "改期咨询", "content": "想把入住改到 8 号",
            "order_id": "order-guest-paid"}
    created = checked(api.post(f"{TOURIST}/tickets", headers=headers, json=body), 201)
    assert created["order_id"] == "order-guest-paid"
    assert created["order_no"] == "ZY0001"
    assert created["status_label"] == "待办理"

    detail = checked(api.get(f"{TOURIST}/tickets/{created['id']}", headers=headers))
    assert detail["order_no"] == "ZY0001"

    bad = {**body, "order_id": "order-other-paid"}
    assert api.post(f"{TOURIST}/tickets", headers=headers, json=bad).status_code == 404


def test_ticket_categories_are_the_three_public_ones(api):
    headers = auth(GUEST)
    for category in ("inquiry", "complaint", "suggestion"):
        created = checked(api.post(f"{TOURIST}/tickets", headers=headers,
                                   json={"category": category, "subject": "主题", "content": "内容"}), 201)
        assert created["category"] == category
    assert api.post(f"{TOURIST}/tickets", headers=headers,
                    json={"category": "refund", "subject": "主题", "content": "内容"}).status_code == 422
