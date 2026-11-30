"""校验澄清降级：模型不可用时不判死这一轮，能用规则就继续问。

本机没有 pytest，用这个脚本直连服务函数验证。
"""

import asyncio
import json
import sys
from datetime import date, timedelta

sys.path.insert(0, ".")

from app.core.exceptions import AgentError
from app.schemas.ai_dialog import INITIAL_DIALOG
from app.services import ai_dialog as service
from app.services import dialog_facts as facts

REFERENCE = date(2026, 12, 1)
TODAY = REFERENCE.isoformat()
RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok), detail))


class StubProvider:
    """可配置的假模型：down 全挂；respond_only 抽取挂但回复正常；up 全正常。"""

    CHAT_MODEL = "stub"
    mode = "down"
    calls = []

    def __init__(self, **_):
        pass

    async def chat(self, system_prompt="", user_prompt="", **_):
        is_extract = "提取当轮意图" in system_prompt
        StubProvider.calls.append("extract" if is_extract else "respond")
        if StubProvider.mode == "down":
            raise AgentError("model down")
        if is_extract:
            if StubProvider.mode == "respond_only":
                raise AgentError("extract down")
            return json.dumps({"intent": "update", "changes": {"destination": "舟山"}})
        return json.dumps({"message": "好的，记下了。你计划哪天出发？", "focus": "travel_time"})

def state_with_city_role(city="舟山"):
    state = facts.empty_state()
    state["pending"]["city_role"] = {"reason": "city_role_ambiguous", "city": city}
    return state


async def scenario_city_role_deterministic():
    StubProvider.mode = "respond_only"
    StubProvider.calls = []
    state = state_with_city_role()
    new_state, result = await service.reply("目的地", INITIAL_DIALOG, state, 2, REFERENCE)
    check("答「目的地」由规则直接落库", new_state["facts"].get("destination") == "舟山", str(new_state["facts"]))
    check("city_role 已清空", "city_role" not in new_state["pending"], str(new_state["pending"]))
    check("抽取没调模型，只调了回复", StubProvider.calls == ["respond"], str(StubProvider.calls))
    check("本轮不算 unclear", result["clarify"]["reason"] is None, str(result["clarify"]))


async def scenario_city_role_model_down():
    StubProvider.mode = "down"
    StubProvider.calls = []
    state = state_with_city_role()
    new_state, result = await service.reply("目的地", INITIAL_DIALOG, state, 2, REFERENCE)
    check("模型全挂时城市仍落库", new_state["facts"].get("destination") == "舟山", str(new_state["facts"]))
    check("模型全挂时返回可继续的消息", bool(result["message"].strip()), result["message"])
    check("规则轮仍算已确认", result["clarify"]["settled"] is True, str(result["clarify"]))
    check("回复走了模板", result["clarify"]["fallback"] is True, str(result["clarify"]))


async def scenario_unparsed_query():
    StubProvider.mode = "down"
    state = facts.empty_state()
    new_state, result = await service.reply("海边", INITIAL_DIALOG, state, 1, REFERENCE)
    check("没听懂时不改事实", new_state["facts"] == {}, str(new_state["facts"]))
    check("没听懂时继续追问目的地", "哪个城市" in result["message"], result["message"])
    check("focus 指向下一项必填", new_state["focus"] == "departure_city", str(new_state["focus"]))
    check("没听懂不占用轮次", result["clarify"]["settled"] is False and result["clarify"]["reason"] == "unclear",
          str(result["clarify"]))


async def scenario_ready_summary():
    StubProvider.mode = "down"
    state = facts.empty_state()
    state["facts"] = {
        "departure_city": "上海", "destination": "舟山", "travel_time": TODAY,
        "days": 3, "traveler_count": 2, "party": {"adults": 2, "children": 0, "elderly": 0},
        "budget_kind": "total", "budget_total": 5000,
    }
    new_state, result = await service.reply("好的", INITIAL_DIALOG, state, 2, REFERENCE)
    check("条件齐了仍返回 ready", result["action"] == "ready", result["action"])
    check("ready 时不追问", "开始" in result["message"], result["message"])


async def scenario_unclear_counter_resets():
    StubProvider.mode = "down"
    state = facts.empty_state()
    state["unclear_count"] = 2
    _, result = await service.reply("海边", INITIAL_DIALOG, state, 3, REFERENCE)
    check("连续没听懂计数递增", result["clarify"]["unclear_count"] == 3, str(result["clarify"]))
    StubProvider.mode = "up"
    new_state, result = await service.reply("去舟山吃海鲜", INITIAL_DIALOG, state, 3, REFERENCE)
    check("正常一轮后计数归零", new_state["unclear_count"] == 0, str(new_state["unclear_count"]))



async def scenario_candidates():
    StubProvider.mode = "down"
    cold = state_with_city_role()
    _, first = await service.reply("嗯？", INITIAL_DIALOG, cold, 2, REFERENCE)
    check("第一次没听懂不给候选", first["candidates"] == [], str(first["candidates"]))
    warm = state_with_city_role()
    warm["unclear_count"] = 1
    _, second = await service.reply("嗯？", INITIAL_DIALOG, warm, 3, REFERENCE)
    check("第二次没听懂给城市角色候选",
          second["candidates"] == ["目的地是舟山", "出发地是舟山"], str(second["candidates"]))
    check("候选时可继续追问", "出发地" in second["message"] and "目的地" in second["message"], second["message"])
    blank = facts.empty_state()
    blank["unclear_count"] = 2
    _, none = await service.reply("嗯？", INITIAL_DIALOG, blank, 3, REFERENCE)
    check("无可推导候选时为空", none["candidates"] == [], str(none["candidates"]))

async def main():
    original = service.DeepSeekProvider
    service.DeepSeekProvider = StubProvider
    try:
        await scenario_city_role_deterministic()
        await scenario_city_role_model_down()
        await scenario_unparsed_query()
        await scenario_ready_summary()
        await scenario_unclear_counter_resets()
        await scenario_candidates()
    finally:
        service.DeepSeekProvider = original

    for name, ok, detail in RESULTS:
        print(f"{'PASS' if ok else 'FAIL'} {name}" + (f"  ({detail})" if detail and not ok else ""))
    failed = [name for name, ok, _ in RESULTS if not ok]
    print(f"\n合计 {len(RESULTS)} 项，通过 {len(RESULTS) - len(failed)}，失败 {len(failed)}")
    raise SystemExit(1 if failed else 0)


asyncio.run(main())




