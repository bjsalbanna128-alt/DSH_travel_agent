"""Preserve the operator HTTP contract for completing an order."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select, text

from app.db.database import reserve_write
from app.db.fulfillment_models import FulfillmentEvent, FulfillmentTask
from app.db.models import User
from app.db.order_models import Order, OrderEvent
from app.services import orders
from test_orders import ADMIN, API, GUEST, OPERATOR, api, auth, create, seed_room, seed_users, sessions

OPERATOR_NAME = "completion-operator"


def completion_url(order_id):
    return f"{ADMIN}/{order_id}/complete"


def prepare_order(sessions, api, *, confirmed=True, task_statuses=()):
    async def run():
        await seed_users(sessions)
        async with sessions.begin() as db:
            operator = await db.get(User, OPERATOR)
            operator.username = OPERATOR_NAME
        product = await seed_room(sessions)
        response = await create(sessions, api, product, nights=2)
        assert response.status_code == 201, response.text
        order_id = response.json()["id"]
        if confirmed:
            paid = api.post(f"{API}/{order_id}/payments", headers=auth(GUEST), json={"idempotency_key": "test-payment"})
            assert paid.status_code == 200, paid.text
            approved = api.post(f"{ADMIN}/{order_id}/approve", headers=auth(OPERATOR), json={})
            assert approved.status_code == 200, approved.text
        async with sessions.begin() as db:
            tasks = (await db.scalars(select(FulfillmentTask).where(
                FulfillmentTask.order_id == order_id,
            ).order_by(FulfillmentTask.service_date))).all()
            assert len(tasks) == (2 if confirmed else 0)
            for task, status in zip(tasks, task_statuses):
                task.status = status
            unused = tasks[len(task_statuses):]
            if unused:
                await db.execute(delete(FulfillmentEvent).where(FulfillmentEvent.task_id.in_([task.id for task in unused])))
                for task in unused:
                    await db.delete(task)
            return order_id, [task.id for task in tasks[:len(task_statuses)]]

    return asyncio.run(run())


def snapshot(sessions, order_id):
    async def read():
        async with sessions() as db:
            order = await db.get(Order, order_id)
            events = (await db.scalars(select(OrderEvent).where(
                OrderEvent.order_id == order_id, OrderEvent.kind == "completed",
            ))).all()
            return order.status, order.version, [
                (event.from_status, event.to_status, event.actor_id, event.actor_name) for event in events
            ]

    return asyncio.run(read())


def test_complete_requires_operator_and_existing_order(api, sessions):
    order_id, _ = prepare_order(sessions, api, task_statuses=("completed", "completed"))
    original = snapshot(sessions, order_id)
    assert api.post(completion_url(order_id)).status_code == 401
    assert api.post(completion_url(order_id), headers=auth(GUEST)).status_code == 403
    missing = api.post(completion_url("missing-order"), headers=auth(OPERATOR))
    assert missing.status_code == 404
    assert missing.json() == {"detail": "订单不存在"}
    assert snapshot(sessions, order_id) == original


def test_non_confirmed_order_retains_original_status_error(api, sessions):
    order_id, _ = prepare_order(sessions, api, confirmed=False)
    original = snapshot(sessions, order_id)
    response = api.post(completion_url(order_id), headers=auth(OPERATOR))
    assert response.status_code == 409
    assert response.json() == {"detail": {"message": "只有已确认的订单可以完成。", "status": "pending_payment"}}
    assert snapshot(sessions, order_id) == original


@pytest.mark.parametrize("task_statuses, completed, unfinished_index", [
    ((), 0, None),
    (("cancelled", "cancelled"), 0, None),
    (("completed", "in_progress"), 1, 1),
])
def test_blocked_completion_keeps_order_and_reports_fulfillment_details(
    api, sessions, task_statuses, completed, unfinished_index,
):
    order_id, task_ids = prepare_order(sessions, api, task_statuses=task_statuses)
    original = snapshot(sessions, order_id)
    response = api.post(completion_url(order_id), headers=auth(OPERATOR))
    assert response.status_code == 409
    assert response.json() == {"detail": {
        "message": "仍有未完成的履约任务，或没有任何实际完成的任务。",
        "total": len(task_statuses), "completed": completed,
        "unfinished": [] if unfinished_index is None else [task_ids[unfinished_index]],
    }}
    assert snapshot(sessions, order_id) == original


@pytest.mark.parametrize("task_statuses", [("completed", "completed"), ("completed", "cancelled")])
def test_success_returns_order_detail_and_repeat_does_not_write_twice(api, sessions, task_statuses):
    order_id, _ = prepare_order(sessions, api, task_statuses=task_statuses)
    original = snapshot(sessions, order_id)
    response = api.post(completion_url(order_id), headers=auth(OPERATOR))
    assert response.status_code == 200, response.text
    detail = api.get(f"{ADMIN}/{order_id}", headers=auth(OPERATOR)).json()
    assert response.json()["id"] == order_id
    assert response.json()["status"] == "completed"
    assert response.json().keys() == detail.keys()
    assert response.json()["items"] == detail["items"]
    assert response.json()["events"] == detail["events"]
    again = api.post(completion_url(order_id), headers=auth(OPERATOR))
    assert again.status_code == 409
    assert again.json() == {"detail": {"message": "只有已确认的订单可以完成。", "status": "completed"}}
    assert snapshot(sessions, order_id) == (
        "completed", original[1] + 1, [("confirmed", "completed", OPERATOR, OPERATOR_NAME)],
    )


def test_concurrent_completion_records_only_one_transition(api, sessions):
    order_id, _ = prepare_order(sessions, api, task_statuses=("completed", "cancelled"))
    original = snapshot(sessions, order_id)
    ready = Barrier(2)

    def complete():
        client = TestClient(api.app, raise_server_exceptions=False)
        try:
            ready.wait(timeout=10)
            return client.post(completion_url(order_id), headers=auth(OPERATOR))
        finally:
            client.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        requests = [pool.submit(complete) for _ in range(2)]
        responses = sorted((job.result(timeout=20) for job in requests), key=lambda response: response.status_code)
    success, conflict = responses
    assert (success.status_code, conflict.status_code) == (200, 409)
    assert conflict.json() == {"detail": {"message": "只有已确认的订单可以完成。", "status": "completed"}}
    assert snapshot(sessions, order_id) == (
        "completed", original[1] + 1, [("confirmed", "completed", OPERATOR, OPERATOR_NAME)],
    )


def test_event_insert_failure_rolls_back_order_completion(api, sessions):
    order_id, _ = prepare_order(sessions, api, task_statuses=("completed", "cancelled"))
    original = snapshot(sessions, order_id)

    async def fail_event_insert():
        async with sessions.begin() as db:
            await db.execute(text("""
                CREATE TRIGGER fail_order_completion_event BEFORE INSERT ON order_events
                WHEN NEW.kind = 'completed'
                BEGIN
                    SELECT RAISE(ABORT, 'test failure when inserting order completion event');
                END;
            """))

    asyncio.run(fail_event_insert())
    response = api.post(completion_url(order_id), headers=auth(OPERATOR))
    assert response.status_code == 500
    assert snapshot(sessions, order_id) == original


def test_completion_service_uses_callers_transaction(api, sessions):
    order_id, _ = prepare_order(sessions, api, task_statuses=("completed", "cancelled"))
    original = snapshot(sessions, order_id)

    async def run():
        async with sessions() as db:
            await reserve_write(db)
            completed = await orders.complete_order(db, order_id, operator_id=OPERATOR, operator_name=OPERATOR_NAME)
            assert (completed.id, completed.status, completed.version) == (order_id, "completed", original[1] + 1)
            await db.rollback()

    asyncio.run(run())
    assert snapshot(sessions, order_id) == original
