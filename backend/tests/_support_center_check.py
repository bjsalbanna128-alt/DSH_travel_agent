"""客服中心接口自检（本机没有 pytest 时用这个跑同一批断言）。"""

import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from secrets import token_hex
from tempfile import mkdtemp

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.pool import NullPool

from app.api import deps, routes, sse, ws
from app.config import settings
from app.core.exceptions import AgentError
from app.db import database
from app.db.models import User
from app.db.order_models import Order
from app.db.support_models import Ticket, utc_now
from app.main import app
from app.services import support_center
from app.services.auth_service import create_access_token

GUEST, OTHER, OPERATOR = "guest", "other", "operator"
RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok), detail))


def auth(account):
    return {"Authorization": f"Bearer {create_access_token(account)}"}


def make_order(order_id, user_id, *, order_no, fund_status="paid", status="confirmed", minutes_ago=0):
    now = utc_now() - timedelta(minutes=minutes_ago)
    return Order(
        id=order_id, order_no=order_no, user_id=user_id, status=status, fund_status=fund_status,
        contact_name="测试游客", contact_phone="13800000000",
        total_sale_fen=128800, total_cost_fen=90000,
        expires_at=now + timedelta(minutes=15), created_at=now, updated_at=now,
    )


class StubProvider:
    CHAT_MODEL = "stub"
    mode = "ok"
    calls = []

    def __init__(self, **_):
        pass

    async def chat(self, system_prompt="", user_prompt="", **_):
        StubProvider.calls.append((system_prompt, user_prompt))
        if StubProvider.mode == "down":
            raise AgentError("offline")
        return "改期需要提交工单，以处理结果为准。"


async def main():
    workdir = Path(mkdtemp(prefix="support-center-"))
    engine = database.create_db_engine(f"sqlite+aiosqlite:///{workdir / 'db.sqlite'}", poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    database.engine = engine
    for module in (database, deps, routes, sse, ws):
        module.async_session = factory
    settings.jwt_secret_key = token_hex(32)

    await database.init_db()
    async with factory.begin() as db:
        db.add_all([
            User(id=GUEST, username=GUEST, role="tourist", email="guest@example.test", password_hash="unused"),
            User(id=OTHER, username=OTHER, role="tourist", email="other@example.test", password_hash="unused"),
            User(id=OPERATOR, username=OPERATOR, role="operator", email="op@example.test", password_hash="unused"),
            make_order("order-guest-paid", GUEST, order_no="ZY0001"),
            make_order("order-guest-unpaid", GUEST, order_no="ZY0002", fund_status="unpaid", status="pending_payment"),
            make_order("order-other-paid", OTHER, order_no="ZY0003"),
        ])
        db.add_all([
            Ticket(id="t-new", number="T-NEW", submitter_id=GUEST, category="inquiry", subject="新单",
                   content="内容", status="new", priority="normal", revision=1,
                   created_at=utc_now(), updated_at=utc_now()),
            Ticket(id="t-processing", number="T-PROC", submitter_id=GUEST, category="complaint", subject="处理中",
                   content="内容", status="processing", priority="normal", revision=1, assignee_id=OPERATOR,
                   created_at=utc_now(), updated_at=utc_now()),
            Ticket(id="t-closed", number="T-CLOSED", submitter_id=GUEST, category="suggestion", subject="已办结",
                   content="内容", status="closed", priority="normal", revision=1, assignee_id=OPERATOR,
                   created_at=utc_now(), updated_at=utc_now()),
        ])

    support_center.DeepSeekProvider = StubProvider
    client = TestClient(app, raise_server_exceptions=False)
    try:
        # 1) 关联订单只给本人已支付
        res = client.get("/api/v1/support/orders", headers=auth(GUEST))
        data = res.json()
        check("订单选择 200", res.status_code == 200, res.text)
        check("只返回本人已支付", [i["order_no"] for i in data["items"]] == ["ZY0001"], str(data))
        check("状态文案", data["items"][0]["status_label"] == "已确认", str(data["items"][0]))
        check("金额换算", data["items"][0]["total_yuan"] == 1288.0, str(data["items"][0]))

        # 2) 智能客服注入订单
        body = {"message": "我订的酒店能改期吗", "order_id": "order-guest-paid"}
        res = client.post("/api/v1/support/assistant", headers=auth(GUEST), json=body)
        result = res.json()
        check("客服 200", res.status_code == 200, res.text)
        check("回复非空", bool(result.get("reply")), str(result))
        check("返回关联订单", (result.get("order") or {}).get("order_no") == "ZY0001", str(result))
        system_prompt, user_prompt = StubProvider.calls[-1]
        check("提示词含订单号", "ZY0001" in system_prompt, system_prompt[:200])
        check("提示词含状态", "已确认" in system_prompt, system_prompt[:200])
        check("用户话进 prompt", "能改期吗" in user_prompt, user_prompt[:200])

        # 3) 越权/未支付订单
        bad = client.post("/api/v1/support/assistant", headers=auth(GUEST),
                          json={"message": "改期", "order_id": "order-other-paid"})
        check("他人订单 404", bad.status_code == 404, bad.text)
        unpaid = client.post("/api/v1/support/assistant", headers=auth(GUEST),
                             json={"message": "改期", "order_id": "order-guest-unpaid"})
        check("未支付订单 404", unpaid.status_code == 404, unpaid.text)

        # 4) 模型不可用降级
        StubProvider.mode = "down"
        res = client.post("/api/v1/support/assistant", headers=auth(GUEST), json={"message": "在吗"})
        degraded = res.json()
        check("降级仍 200", res.status_code == 200, res.text)
        check("degraded=true", degraded.get("degraded") is True, str(degraded))
        check("降级有兜底话术", bool(degraded.get("reply")), str(degraded))
        StubProvider.mode = "ok"

        # 5) 工单状态分组
        pending = client.get("/api/v1/tickets?status_group=pending", headers=auth(GUEST)).json()
        check("待办理含新单与处理中",
              {i["id"] for i in pending["items"]} == {"t-new", "t-processing"}, str(pending))
        closed = client.get("/api/v1/tickets?status_group=closed", headers=auth(GUEST)).json()
        check("已办结只有已结单", [i["id"] for i in closed["items"]] == ["t-closed"], str(closed))
        check("已办结文案", closed["items"][0]["status_label"] == "已办结", str(closed))
        everything = client.get("/api/v1/tickets", headers=auth(GUEST)).json()
        check("不传分组返回全部", everything["total"] == 3, str(everything))
        admin_res = client.get("/api/v1/admin/tickets", headers=auth(OPERATOR))
        check("运营工单列表不受影响", admin_res.status_code == 200, admin_res.text)

        # 6) 建单关联订单
        created_res = client.post("/api/v1/tickets", headers=auth(GUEST), json={
            "category": "inquiry", "subject": "改期咨询", "content": "想把入住改到 8 号",
            "order_id": "order-guest-paid",
        })
        created = created_res.json()
        check("建单 201", created_res.status_code == 201, created_res.text)
        check("详情带订单号", created.get("order_no") == "ZY0001", str(created))
        check("详情带状态文案", created.get("status_label") == "待办理", str(created))
        detail = client.get(f"/api/v1/tickets/{created['id']}", headers=auth(GUEST)).json()
        check("详情接口带订单号", detail.get("order_no") == "ZY0001", str(detail))
        forbidden = client.post("/api/v1/tickets", headers=auth(GUEST), json={
            "category": "inquiry", "subject": "x", "content": "y", "order_id": "order-other-paid",
        })
        check("关联他人订单 404", forbidden.status_code == 404, forbidden.text)

        # 7) 三分类
        for category in ("inquiry", "complaint", "suggestion"):
            res = client.post("/api/v1/tickets", headers=auth(GUEST),
                              json={"category": category, "subject": "主题", "content": "内容"})
            check(f"分类 {category} 可用", res.status_code == 201, res.text)
        invalid = client.post("/api/v1/tickets", headers=auth(GUEST),
                              json={"category": "refund", "subject": "主题", "content": "内容"})
        check("非法分类 422", invalid.status_code == 422, invalid.text)
    finally:
        client.close()
        await engine.dispose()

    for name, ok, detail in RESULTS:
        print(f"{'PASS' if ok else 'FAIL'} {name}" + (f"  << {detail}" if detail and not ok else ""))
    failed = [name for name, ok, _ in RESULTS if not ok]
    print(f"\n合计 {len(RESULTS)} 项，通过 {len(RESULTS) - len(failed)}，失败 {len(failed)}")
    return 1 if failed else 0


raise SystemExit(asyncio.run(main()))
