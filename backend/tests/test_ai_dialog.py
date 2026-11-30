import asyncio
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from threading import Barrier
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select, text

from app.api import sse, ws
from app.core.exceptions import LLMCallError
from app.db import database
from app.db.ai_dialog_models import DialogContext, DialogDraft, DialogPlanningStart, DialogSession, DialogTurn, DialogVersion
from app.graph.nodes.parse_request import parse_request_node
from app.services import ai_dialog, chroma_store, trip_store, user_profile_store
from app.services.dialog_facts import CORE, apply_proposal, empty_state, legacy_state, missing_fields, parse_travel_date
from app.schemas.ai_dialog import DialogProposal
from test_recommendations import api, auth, engine, ok  # noqa: F401

DIALOG = "/api/v1/admin/ai/dialog-config"
CHAT = "/api/v1/chat/clarify"
STREAM = "/api/v1/trips/stream"
TODAY = date(2026, 11, 29)


@pytest.fixture
def model(monkeypatch):
    calls = []
    proposals = {}

    async def answer(self, *, system_prompt, user_prompt, **kwargs):
        data = json.loads(user_prompt)
        calls.append(data)
        query = data["latest"]
        proposed = proposals.get(query, {"intent": "update"})
        if isinstance(proposed, Exception):
            raise proposed
        if isinstance(proposed, str):
            return proposed
        if system_prompt == ai_dialog.EXTRACT:
            return json.dumps(proposed, ensure_ascii=False)
        message = "哈哈，有自信很棒。" if proposed["intent"] == "chat" else "我们继续聊。"
        if data["dates_to_repeat"]:
            message += "日期：" + "或".join(data["dates_to_repeat"])
        if data["confirmed"].get("budget_total"):
            message += f"总额 {data['confirmed']['budget_total']:g} 元。"
        message += f"〔{data['style']['tone']}〕"
        focus = data["pending"][0]["field"] if data["pending"] else next(iter(data["missing"]), None)
        return json.dumps({"message": message, "focus": None if focus == "intent" else focus}, ensure_ascii=False)

    monkeypatch.setattr(ai_dialog.DeepSeekProvider, "chat", answer)
    monkeypatch.setattr(ai_dialog, "reference_date", lambda: TODAY)
    return SimpleNamespace(calls=calls, proposals=proposals)


def post(api, thread, query, turn=1, account="guest", **legacy):
    return api.post(CHAT, headers=auth(account), json={"thread_id": thread, "query": query, "turn": turn, **legacy})


@pytest.mark.parametrize("reported_focus", [None, "days"])
def test_bare_departure_city_survives_model_mistag_and_same_turn_retry(api, model, monkeypatch, reported_focus):
    opening = "你好，我想去北京"
    model.proposals[opening] = {"intent": "update", "changes": {"destination": "北京"}}
    model.proposals["丽水"] = {"intent": "update", "changes": {"destination": "丽水市"}}
    previous_chat = ai_dialog.DeepSeekProvider.chat
    attempts = 0

    async def scripted(self, **kwargs):
        nonlocal attempts
        data = json.loads(kwargs["user_prompt"])
        if kwargs["system_prompt"] == ai_dialog.RESPOND and data["latest"] == opening:
            return json.dumps({"message": "好的，北京记下了。你从哪个城市出发呢？", "focus": reported_focus})
        if kwargs["system_prompt"] == ai_dialog.EXTRACT and data["latest"] == "丽水":
            assert data["previous_question_field"] == "departure_city"
            attempts += 1
            if attempts == 1:
                raise LLMCallError("temporary failure")
        if kwargs["system_prompt"] == ai_dialog.RESPOND and data["latest"] == "丽水":
            assert data["confirmed"] == {"destination": "北京", "departure_city": "丽水"}
            assert data["city_answer"] == {"departure_city": "丽水"}
            return json.dumps({"message": "好，从丽水出发去北京。你打算哪天出发？", "focus": "travel_time"})
        return await previous_chat(self, **kwargs)

    monkeypatch.setattr(ai_dialog.DeepSeekProvider, "chat", scripted)
    assert ok(post(api, "city-short", opening))["travel_request"] == {"destination": "北京"}
    missed = ok(post(api, "city-short", "丽水", 2))
    assert missed["clarify"]["reason"] == "unclear" and missed["turn"] == 1
    assert missed["travel_request"] == {"destination": "北京"}
    response = ok(post(api, "city-short", "丽水", 2))
    assert response["travel_request"] == {"destination": "北京", "departure_city": "丽水"}
    assert "departure_city" not in response["missing_fields"]
    assert ok(post(api, "city-short", "丽水", 2)) == response
    assert attempts == 2


def test_destination_short_answer_and_explicit_city_change(api, model, monkeypatch):
    model.proposals["我从北京出发"] = {"intent": "update", "changes": {"departure_city": "北京"}}
    model.proposals["暂时还没想好"] = {"intent": "chat"}
    model.proposals["丽水。"] = {"intent": "update", "changes": {"departure_city": "丽水"}}
    model.proposals["目的地改成上海"] = {"intent": "update", "changes": {"destination": "上海"}}
    previous_chat = ai_dialog.DeepSeekProvider.chat

    async def scripted(self, **kwargs):
        data = json.loads(kwargs["user_prompt"])
        if kwargs["system_prompt"] == ai_dialog.RESPOND and data["latest"] == "我从北京出发":
            return json.dumps({"message": "从北京出发。你想去哪个城市？", "focus": None})
        if kwargs["system_prompt"] == ai_dialog.RESPOND and data["latest"] == "暂时还没想好":
            return json.dumps({"message": "没关系，可以慢慢想。", "focus": None})
        return await previous_chat(self, **kwargs)

    monkeypatch.setattr(ai_dialog.DeepSeekProvider, "chat", scripted)
    assert ok(post(api, "city-short", "我从北京出发"))["travel_request"] == {"departure_city": "北京"}
    original = ok(post(api, "city-short", "暂时还没想好", 2))
    assert original["travel_request"] == {"departure_city": "北京"}
    short = ok(post(api, "city-short", "丽水。", 3))
    assert short["travel_request"] == {"departure_city": "北京", "destination": "丽水"}
    changed = ok(post(api, "city-short", "目的地改成上海", 4))
    assert changed["travel_request"] == {"departure_city": "北京", "destination": "上海"}


def test_combined_city_and_days_question_still_accepts_number_only(api, model, monkeypatch):
    model.proposals["想去北京"] = {"intent": "update", "changes": {"destination": "北京"}}
    previous_chat = ai_dialog.DeepSeekProvider.chat

    async def scripted(self, **kwargs):
        data = json.loads(kwargs["user_prompt"])
        if kwargs["system_prompt"] == ai_dialog.RESPOND and data["latest"] == "想去北京":
            return json.dumps({"message": "想玩几天？你从哪个城市出发呢？", "focus": "days"})
        return await previous_chat(self, **kwargs)

    monkeypatch.setattr(ai_dialog.DeepSeekProvider, "chat", scripted)
    ok(post(api, "city-short", "想去北京"))
    result = ok(post(api, "city-short", "3", 2))
    assert result["travel_request"] == {"destination": "北京", "days": 3}


@pytest.mark.parametrize("city_proposal", [
    {"changes": {"departure_city": "上海", "preferences": ["逛街"]}},
    {"changes": {"preferences": ["逛街"]}, "ambiguous_city": "上海"},
    {"changes": {"destination": "上海市", "preferences": ["逛街"]}},
])
def test_ambiguous_city_requests_rephrasing_and_keeps_clear_facts(api, model, city_proposal):
    query = "闺蜜上海 4 天逛街"
    model.proposals[query] = {"intent": "update", **city_proposal}
    model.proposals["从丽水出发，去上海玩"] = {
        "intent": "update", "changes": {"departure_city": "丽水", "destination": "上海"},
    }
    first = ok(post(api, "city-role", query))
    assert first["action"] == "ask" and first["planning_summary"] is None
    assert first["travel_request"] == {"days": 4, "preferences": ["逛街"]}
    assert first["pending"] == [{"field": "city_role", "reason": "city_role_ambiguous", "city": "上海"}]
    assert all(word in first["message"] for word in ("上海", "出发地", "目的地", "重新说"))
    assert ok(post(api, "city-role", query)) == first
    continued = ok(post(api, "city-role", "从丽水出发，去上海玩", 2))
    assert continued["pending"] == []
    assert continued["travel_request"] == {
        "departure_city": "丽水", "destination": "上海", "days": 4, "preferences": ["逛街"],
    }


def test_ambiguous_city_preserves_ready_trip_until_role_is_explicit(api, model):
    original = ready(api, model, "city-role")
    query = "和朋友上海 4 天逛街"
    model.proposals[query] = {"intent": "update", "changes": {"departure_city": "上海"}}
    model.proposals["确认"] = {"intent": "confirm"}
    model.proposals["上海"] = {"intent": "update", "changes": {"destination": "上海"}}
    with api.websocket_connect("/ws/chat/city-role") as socket:
        socket.send_json({"type": "auth", "token": auth("guest")["Authorization"].split()[1]})
        assert socket.receive_json()["type"] == "authenticated"
        socket.send_json({"type": "chat", "query": query, "turn": 4})
        first = socket.receive_json()
    assert first["action"] == "ask"
    assert first["travel_request"] == {**original["travel_request"], "days": 4}
    for turn, short in enumerate(("确认", "上海"), start=5):
        still_pending = ok(post(api, "city-role", short, turn))
        assert still_pending["travel_request"] == first["travel_request"]
        assert still_pending["pending"] == first["pending"] and still_pending["action"] == "ask"
    continued = ok(post(api, "city-role", "是目的地", 7))
    assert continued["action"] == "ready" and continued["pending"] == []
    assert continued["travel_request"] == {**first["travel_request"], "destination": "上海"}


def test_explicit_city_roles_and_trial_city_clarification(api, model):
    query = "上海出发，在上海逛街 4 天"
    ambiguous = "周末上海逛街"
    model.proposals.update({
        ambiguous: {"intent": "update", "ambiguous_city": "上海"},
        query: {"intent": "update", "changes": {"departure_city": "上海", "destination": "上海"}},
        "和闺蜜去上海逛街 4 天": {"intent": "update", "changes": {"departure_city": "上海"}},
    })
    trial = ok(api.post(f"{DIALOG}/trial", json={"expected_revision": 1, "query": ambiguous}))
    assert trial["collected"] == {} and trial["pending"][0]["field"] == "city_role"
    corrected = ok(api.post(f"{DIALOG}/trial", json={
        "expected_revision": 1, "query": query, "continuation": trial["continuation"],
    }))
    assert corrected["collected"] == {"departure_city": "上海", "destination": "上海", "days": 4}
    assert corrected["pending"] == []
    shortcut = ok(post(api, "shortcut", "和闺蜜去上海逛街 4 天"))
    assert shortcut["travel_request"] == {"destination": "上海", "days": 4}
    assert shortcut["pending"] == []


def test_legacy_history_only_imports_city_with_role_evidence():
    prior = {"destination": "上海", "departure_city": "丽水"}
    history = [
        {"role": "user", "content": "闺蜜上海 4 天逛街"},
        {"role": "agent", "content": "你从哪个城市出发呢？"},
        {"role": "user", "content": "丽水"},
    ]
    assert legacy_state(prior, history, 3, TODAY)["facts"] == {"days": 4, "departure_city": "丽水"}


@pytest.mark.parametrize(("suffix", "details", "kept_details"), [
    ("", {"party": {"adults": None, "children": None, "elderly": None}}, {}),
    ("，想轻松游", {"party": {"adults": 2, "children": 0, "elderly": None}, "preferences": ["轻松游"]},
     {"preferences": ["轻松游"]}),
    ("", {"party": {"adults": None, "elderly": None}, "special_requirements": "带爸妈"}, {}),
    ("，喜欢散步，希望少走台阶", {"preferences": ["散步", None], "special_requirements": ["少走台阶"]},
     {"special_requirements": ["少走台阶"]}),
])
def test_malformed_optional_details_do_not_discard_confirmed_facts(api, model, suffix, details, kept_details):
    query = "带爸妈去三亚 5 天" + suffix
    model.proposals[query] = {
        "intent": "update", "changes": {"destination": "三亚", "days": 5, **details},
    }
    first = ok(post(api, "optional-details", query))
    expected = {"destination": "三亚", "days": 5, **kept_details}
    assert first["travel_request"] == expected
    assert first["action"] == "ask" and "traveler_count" in first["missing_fields"]
    assert ok(post(api, "optional-details", query)) == first

    continued = ok(post(api, "optional-details", "一共3个人", 2))
    assert continued["travel_request"] == {**expected, "traveler_count": 3}
    assert "traveler_count" not in continued["missing_fields"]


def test_invalid_core_value_still_allows_retrying_the_same_turn(api, model):
    query = "去三亚五天，2个大人和1个孩子"
    changes = {"destination": "三亚", "party": {"adults": 2, "children": 1, "elderly": 0}}
    model.proposals[query] = {"intent": "update", "changes": {**changes, "days": "5"}}
    missed = ok(post(api, "optional-details", query))
    assert missed["clarify"]["reason"] == "unclear" and missed["travel_request"] == {}

    model.proposals[query] = {"intent": "update", "changes": {**changes, "days": 5}}
    result = ok(post(api, "optional-details", query))
    assert result["travel_request"] == {**changes, "days": 5, "traveler_count": 3}


@pytest.mark.parametrize("field", CORE)
def test_each_of_six_fields_required(field):
    full = dict(departure_city="上海", destination="上海", travel_time="2026-12-01",
                days=3, traveler_count=2, budget_kind="unlimited")
    full.pop("budget_kind" if field == "budget_total" else field)
    assert missing_fields(full) == [field]


@pytest.mark.parametrize("source, reference, expected, duration, issue", [
    ("12.1", TODAY, "2026-12-01", None, None),
    ("1.2", date(2026, 12, 29), "2027-01-02", None, None),
    ("明天", TODAY, "2026-11-30", None, None),
    ("2027年2月29日", TODAY, None, None, "date_invalid"),
    ("冬天", TODAY, None, None, "date_unspecified"),
    ("12/1", TODAY, None, None, "date_ambiguous"),
    ("12月1日至3日", TODAY, "2026-12-01", 3, None),
    ("12月30日到1月2日", TODAY, "2026-12-30", 4, None),
    ("2026-10-01", TODAY, None, None, "date_invalid"),
])
def test_date_rules(source, reference, expected, duration, issue):
    start, days, pending = parse_travel_date(source, reference)
    assert (start, days, pending["reason"] if pending else None) == (expected, duration, issue)


def test_party_budget_and_duration_rules():
    def turn(previous, line, changes=None, clear=()):
        return apply_proposal(previous, DialogProposal.model_validate({
            "intent": "update", "changes": changes or {}, "clear": list(clear),
        }), line, 1, TODAY)

    state = turn(empty_state(), "和家人去，预算0元")
    assert "traveler_count" not in state["facts"] and "budget_total" not in state["facts"]
    assert state["pending"]["budget_total"]["reason"] == "budget_ambiguous"
    state = turn(state, "人均2000元")
    assert state["pending"]["budget_total"]["reason"] == "per_person_requires_count"
    state = turn(state, "2大1小")
    assert state["facts"]["traveler_count"] == 3 and state["facts"]["budget_total"] == 6000
    assert state["facts"]["party"] == {"adults": 2, "children": 1, "elderly": 0}
    state = turn(state, "改成四个人")
    assert state["facts"]["traveler_count"] == 4 and "party" not in state["facts"]
    state = turn(state, "撤回人数", clear=["traveler_count"])
    assert "traveler_count" not in state["facts"]
    state = turn(state, "预算不限")
    assert state["facts"]["budget_kind"] == "unlimited" and "budget_total" not in state["facts"]
    state = turn(state, "12月1日至3日，玩2天", {"date_text": "12月1日"})
    assert state["pending"]["travel_time"]["reason"] == "duration_mismatch"
    assert "travel_time" not in state["facts"]
    state = turn(state, "那就玩3天")
    assert state["facts"]["travel_time"] == "2026-12-01" and state["facts"]["days"] == 3
    state = turn({**empty_state(), "focus": "travel_time"}, "今天好累，这趟少安排几个景点", {"date_text": "今天"})
    assert "travel_time" not in state["facts"]
    assert turn(empty_state(), "人数为3位")["facts"]["traveler_count"] == 3
    assert turn(empty_state(), "12月8日返程")["facts"] == {}


def test_single_future_candidate_requires_confirmation_and_two_require_a_choice(api, model):
    original = ready(api, model)
    model.proposals["确认"] = {"intent": "confirm", "focus": "travel_time"}
    late = ok(post(api, "dialog", "只把日期改到10月1日", 4))
    assert late["pending"][0]["options"] == ["2027-10-01"]
    assert late["action"] == "ask" and "travel_time" not in late["travel_request"]
    confirmed = ok(post(api, "dialog", "确认", 5))
    assert confirmed["travel_request"] == {**original["travel_request"], "travel_time": "2027-10-01"}
    multiple = ok(post(api, "dialog", "把日期改到12/1", 6))
    assert len(multiple["pending"][0]["options"]) == 2
    still_pending = ok(post(api, "dialog", "确认", 7))
    assert still_pending["action"] == "ask"
    chosen = ok(post(api, "dialog", "确认2026年12月1日出发", 8))
    assert chosen["action"] == "ready" and chosen["travel_request"]["travel_time"] == "2026-12-01"


FIRST = "我想去成都，3天，2人，预算8000元"
DEPART = "从北京出发"
RESTART = "全部重新规划，这次从上海去大理，人数照旧"


def script(model):
    model.proposals.update({
        FIRST: {"intent": "update", "changes": {"destination": "成都"}},
        DEPART: {"intent": "update", "changes": {"departure_city": "北京"}},
        "我真帅": {"intent": "chat"},
        "今天好累": {"intent": "chat"},
        "今天好累，这趟少安排几个景点": {"intent": "update", "changes": {"pace": "relaxed",
                                                                 "special_requirements": ["少安排几个景点"]}},
        "我想换个玩法": {"intent": "uncertain"},
        RESTART: {"intent": "restart", "changes": {"departure_city": "上海", "destination": "大理"},
                  "inherit": ["traveler_count", "budget_total"]},
        "出发日期改成冬天": {"intent": "update", "changes": {"date_text": "冬天"}},
    })


def ready(api, model, thread="dialog"):
    script(model)
    first = ok(post(api, thread, FIRST))
    assert set(first["missing_fields"]) == {"departure_city", "travel_time"}
    assert first["travel_request"] == dict(destination="成都", days=3, traveler_count=2, budget_total=8000, budget_kind="amount")
    ok(post(api, thread, DEPART, 2))
    result = ok(post(api, thread, "12.1", 3))
    assert result["action"] == "ready" and "2026年12月1日" in result["message"]
    return result


def test_natural_turns_correction_reset_and_ws(api, model):
    original = ready(api, model)
    with api.websocket_connect("/ws/chat/dialog") as socket:
        socket.send_json({"type": "auth", "token": auth("guest")["Authorization"].split()[1]})
        assert socket.receive_json()["type"] == "authenticated"
        socket.send_json({"type": "chat", "query": "我真帅", "turn": 4})
        chat = socket.receive_json()
        assert chat["type"] == "clarify" and "自信" in chat["message"]
        assert chat["action"] == "ready" and chat["travel_request"] == original["travel_request"]
        socket.send_json({"type": "chat", "query": "我想换个玩法", "turn": 5})
        paused = socket.receive_json()
        assert paused["action"] == "ask" and paused["missing_fields"] == []
        assert paused["pending"] == [{"field": "intent", "reason": "adjust_or_restart"}]
    edited = ok(post(api, "dialog", "只把日期改到12月8日", 6))
    assert edited["travel_request"] == {**original["travel_request"], "travel_time": "2026-12-08"}
    ambiguous = ok(post(api, "dialog", "出发日期改成冬天", 7))
    assert ambiguous["action"] == "ask" and "travel_time" not in ambiguous["travel_request"]
    restart = ok(post(api, "dialog", RESTART, 8))
    assert restart["segment_start_turn"] == 8 and restart["action"] == "ask"
    assert restart["travel_request"] == {"departure_city": "上海", "destination": "大理", "traveler_count": 2}
    assert ok(post(api, "dialog", RESTART, 8)) == restart
    assert post(api, "dialog", "另一个输入", 8).status_code == 409
    final = ok(post(api, "dialog", "2026-12-10出发，4天，预算不限", 9))
    assert final["action"] == "ready" and "从上海到大理" in final["planning_summary"]
    extraction = model.calls[-2]
    assert [item["content"] for item in extraction["recent"] if item["role"] == "user"] == [RESTART]
    assert "成都" not in json.dumps(extraction, ensure_ascii=False)
    reset = ok(post(api, "dialog", "重新规划", 10))
    assert reset["travel_request"] == {} and reset["segment_start_turn"] == 10
    assert reset["action"] == "ask"


def test_chat_failure_retries_and_equal_thread_isolation(api, model, monkeypatch):
    original = ready(api, model)
    model.proposals["坏结果"] = '{"intent":"update","changes":{'
    model.proposals["模型断开"] = LLMCallError("offline")
    for text in ("坏结果", "模型断开"):
        missed = ok(post(api, "dialog", text, 4))
        assert missed["clarify"]["reason"] == "unclear" and missed["turn"] == 3
    original_reply = ai_dialog.reply

    async def race(query, *args):
        await asyncio.to_thread(barrier.wait, 10)
        return await original_reply(query, *args)

    barrier = Barrier(2)
    monkeypatch.setattr(ai_dialog, "reply", race)
    with ThreadPoolExecutor(max_workers=2) as workers:
        replies = list(workers.map(lambda query: post(api, "dialog", query, 4), ("预算9000元", "预算7000元")))
    assert sorted(r.status_code for r in replies) == [200, 409]
    monkeypatch.setattr(ai_dialog, "reply", original_reply)
    winner = next(r.json() for r in replies if r.status_code == 200)
    assert winner["travel_request"]["travel_time"] == original["travel_request"]["travel_time"]
    isolated = ok(post(api, "dialog", "我真帅", account="editor-two"))
    assert isolated["travel_request"] == {} and isolated["action"] == "ask"
    assert ok(post(api, "dialog", "今天好累", 5))["travel_request"] == winner["travel_request"]
    reduced = ok(post(api, "dialog", "今天好累，这趟少安排几个景点", 6))
    assert reduced["travel_request"]["pace"] == "relaxed"


def test_invalid_date_reply_and_timeout_do_not_write_the_turn(api, model, monkeypatch):
    original = ready(api, model)
    previous_chat = ai_dialog.DeepSeekProvider.chat

    async def wrong_date(self, **kwargs):
        if kwargs["system_prompt"] == ai_dialog.RESPOND:
            return '{"message":"日期是2026年12月9日。","focus":null}'
        return await previous_chat(self, **kwargs)

    monkeypatch.setattr(ai_dialog.DeepSeekProvider, "chat", wrong_date)
    wrong = ok(post(api, "dialog", "只把日期改到12月8日", 4))
    assert wrong["clarify"]["fallback"] is True and wrong["clarify"]["settled"] is False
    assert wrong["turn"] == 3

    async def delayed(self, **kwargs):
        await asyncio.sleep(10)

    monkeypatch.setattr(ai_dialog, "MODEL_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(ai_dialog.DeepSeekProvider, "chat", delayed)
    late = ok(post(api, "dialog", "只把日期改到12月8日", 4))
    assert late["clarify"]["retryable"] is True and late["turn"] == 3
    monkeypatch.setattr(ai_dialog, "MODEL_TIMEOUT_SECONDS", 35)
    monkeypatch.setattr(ai_dialog.DeepSeekProvider, "chat", previous_chat)
    latest = ok(post(api, "dialog", "我真帅", 4))
    assert latest["travel_request"] == original["travel_request"]


def test_legacy_sqlite_upgrade_is_repeatable(api, model):
    async def use_old_tables():
        async with database.engine.begin() as db:
            await db.execute(text("DROP TABLE ai_dialog_planning_starts"))
            await db.execute(text("DROP TABLE ai_dialog_contexts"))
            await db.execute(text("UPDATE ai_dialog_versions SET config = '{\"introduction\":\"旧开场\"}' WHERE version = 1"))
        await database.init_db()
        await database.init_db()
        async with database.async_session() as db:
            assert (await db.get(DialogVersion, 1)).config == {"introduction": "旧开场"}

    asyncio.run(use_old_tables())
    first = ready(api, model, "after-upgrade")
    assert first["action"] == "ready"


def test_trial_and_publish_pinned_version_with_legacy_history(api, model):
    marker = "不应进入模型的旧模板"
    old_config = {"introduction": marker, "questions": {"days": marker}, "required": ["days"], "default_budget": 0}
    historic = {"message": marker, "action": "ready", "travel_request": {"adults": 2, "budget_total": 0}, "turn": 1}

    async def seed_legacy():
        async with database.async_session.begin() as db:
            (await db.get(DialogDraft, 1)).config = old_config
            (await db.get(DialogVersion, 1)).config = old_config
            db.add(DialogSession(user_id="guest", thread_id="legacy", version=1, turn=1, answers=historic["travel_request"]))
            await db.flush()
            db.add(DialogTurn(user_id="guest", thread_id="legacy", turn=1,
                              query_hash=hashlib.sha256(b"historical").hexdigest(), result=historic))

    asyncio.run(seed_legacy())
    assert api.get(DIALOG, headers=auth("guest")).status_code == 403
    config = ok(api.get(DIALOG))["config"]
    assert config["schema_version"] == 2 and config["optional_topics"] == []
    assert post(api, "legacy", "historical").json()["message"] == marker
    assert api.put(f"{DIALOG}/draft", json={"expected_revision": 1, "config": old_config}).status_code == 422
    script(model)
    initial = ok(api.post(f"{DIALOG}/trial", json={"expected_revision": 1, "query": FIRST}))
    assert initial["travel_request"]["traveler_count"] == 2
    assert marker not in json.dumps(model.calls, ensure_ascii=False)
    styled = {**config, "tone": "轻松明快", "optional_topics": ["美食偏好"]}
    saved = ok(api.put(f"{DIALOG}/draft", json={"expected_revision": 1, "config": styled}))
    assert api.post(f"{DIALOG}/trial", json={"expected_revision": 1, "query": "你好",
                                         "continuation": initial["continuation"]}).status_code == 409
    trial = ok(api.post(f"{DIALOG}/trial", json={"expected_revision": saved["revision"], "query": FIRST}))
    continued = ok(api.post(f"{DIALOG}/trial", json={"expected_revision": saved["revision"], "query": DEPART,
                                                   "continuation": trial["continuation"]}))
    assert continued["turn"] == 2 and "轻松明快" in continued["message"]
    assert api.post(f"{DIALOG}/trial", headers=auth("editor-two"), json={"expected_revision": saved["revision"],
                    "query": DEPART, "continuation": trial["continuation"]}).status_code == 409
    assert api.put(f"{DIALOG}/draft", json={"expected_revision": 1, "config": styled}).status_code == 409
    ok(api.post(f"{DIALOG}/publish", json={"expected_revision": saved["revision"]}))
    legacy = ok(post(api, "legacy", "我真帅", 2))
    assert legacy["action"] == "ask" and legacy["travel_request"] == {}
    assert "轻松明快" not in legacy["message"] and "轻松明快" in ok(post(api, "new", FIRST))["message"]
    assert marker not in json.dumps(model.calls, ensure_ascii=False)

    async def verify():
        async with database.async_session() as db:
            assert (await db.get(DialogVersion, 1)).config == old_config
            assert await db.scalar(select(func.count()).select_from(DialogSession)) == 2
            assert await db.scalar(select(func.count()).select_from(DialogContext)) == 2
    asyncio.run(verify())


@pytest.mark.parametrize("outcome", ["saved", "failed", "old_confirmed"])
def test_sse_dialog_draft_replacement_requires_current_consent(api, model, monkeypatch, outcome):
    original = ready(api, model)

    def itinerary(title):
        return {"title": title, "destination": "成都", "duration_days": 3,
                "total_budget_estimate_cny": 2100, "day_plans": []}

    async def seed():
        async with database.async_session.begin() as db:
            draft = await trip_store.save_trip(db, "old-plan", itinerary("原草稿"), "guest", status="draft")
            return draft.id, draft.version

    old_id, old_version = asyncio.run(seed())
    observed = []

    async def graph(state, config):
        observed.append(state)
        if outcome == "failed":
            return
        if outcome == "old_confirmed":
            async with database.async_session.begin() as db:
                await trip_store.apply_draft_decision(db, old_id, "guest", old_version)
        yield {"__interrupt__": (SimpleNamespace(value={}),)}

    async def snapshot(config):
        return SimpleNamespace(values={"itinerary": itinerary("新草稿"), "travel_request": {"destination": "成都"}})

    async def profile(_):
        return ""

    monkeypatch.setattr(sse, "async_session", database.async_session)
    monkeypatch.setattr(sse, "travel_graph", SimpleNamespace(astream=graph, aget_state=snapshot))
    monkeypatch.setattr(user_profile_store, "get_profile_context", profile)
    monkeypatch.setattr(chroma_store, "get_chroma_store", lambda: SimpleNamespace(search_similar_trips=lambda **kwargs: []))

    payload = {"thread_id": "new-plan", "dialog_ref": {"thread_id": "dialog", "turn": original["turn"]}}
    account = auth("guest")
    blocked = api.post(STREAM, headers=account, json=payload)
    assert blocked.status_code == 409 and observed == []
    detail = blocked.json()["detail"]
    assert detail["code"] == "draft_exists"
    assert (detail["draft"]["id"], detail["draft"]["version"]) == (old_id, old_version)

    result = api.post(STREAM, headers=account, json={
        **payload, "replace_draft_id": old_id, "replace_draft_version": old_version,
    })
    assert result.status_code == 200 and len(observed) == 1
    assert observed[0]["messages"][0].content == original["planning_summary"]
    assert f"event: {'approval_required' if outcome == 'saved' else 'error'}" in result.text

    async def inspect_result():
        async with database.async_session() as db:
            old = await trip_store.get_trip(db, old_id, user_id="guest")
            new = await trip_store.get_trip_by_thread(db, "new-plan", user_id="guest")
            assert await db.scalar(select(func.count()).select_from(DialogPlanningStart)) == 1
            assert old["status"] == {"saved": "archived", "failed": "draft", "old_confirmed": "completed"}[outcome]
            if outcome == "saved":
                assert new["status"] == "draft" and new["title"] == "新草稿"
            else:
                assert new is None

    asyncio.run(inspect_result())


def test_sse_handoff_is_authoritative_and_mcp_direct_remains_compatible(api, model, monkeypatch):
    last = ready(api, model)
    recent = ok(post(api, "dialog", "我真帅", 4))
    assert recent["planning_summary"] == last["planning_summary"]
    observed, searches = [], []

    async def graph(state, config):
        observed.append(state)
        yield {"parse_request": await parse_request_node(state)} if state.get("skip_parse") else {"supervisor": {}}

    async def profile(user_id):
        return ""

    monkeypatch.setattr(sse, "async_session", database.async_session)
    monkeypatch.setattr(sse, "travel_graph", SimpleNamespace(astream=graph))
    monkeypatch.setattr(user_profile_store, "get_profile_context", profile)
    monkeypatch.setattr(chroma_store, "get_chroma_store", lambda: SimpleNamespace(
        search_similar_trips=lambda **kwargs: searches.append(kwargs["query"]) or [],
    ))

    def stream(turn, thread, account="guest"):
        return api.post(STREAM, headers=auth(account), json={
            "thread_id": thread, "dialog_ref": {"thread_id": "dialog", "turn": turn},
            "query": "错误的旧消息", "travel_request": {"destination": "错误城市", "adults": 50},
        })

    assert stream(3, "old").status_code == 409
    assert stream(4, "other", "editor-two").status_code == 404
    assert stream(4, "dialog").status_code == 422
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(lambda thread: stream(4, thread), ("plan-a", "plan-b")))
    assert sorted(row.status_code for row in results) == [200, 409]
    text = next(row.text for row in results if row.status_code == 200)
    assert "event: agent_done" in text and "event: error" in text
    assert len(observed) == 1 and observed[0]["messages"][0].content == recent["planning_summary"] == searches[0]
    assert observed[0]["travel_request"]["destination"] == "成都" and observed[0]["travel_request"]["adults"] == 2
    direct = api.post(STREAM, headers=auth("guest"), json={"query": "MCP 直连北京", "thread_id": "mcp"})
    assert direct.status_code == 200 and observed[-1]["messages"][0].content == "MCP 直连北京"
    assert not observed[-1].get("skip_parse")


