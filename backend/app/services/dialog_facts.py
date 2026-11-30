"""Deterministic validation and resolution of planning facts."""

import re
from datetime import date, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from app.services.vehicle_routes import explicit_arrival

BEIJING = ZoneInfo("Asia/Shanghai")
CORE = ("departure_city", "destination", "travel_time", "days", "traveler_count", "budget_total")
LABELS = dict(zip(CORE, ("出发地", "目的地", "出发日期", "游玩天数", "出行人数", "整趟总预算")))
LABELS.update(preferences="偏好", special_requirements="旅行要求", pace="节奏", flight_arrival="接机信息")
CHINESE = dict(zip("零一二三四五六七八九", range(10))) | {"两": 2, "〇": 0}
UNITS = {"十": 10, "百": 100, "千": 1000, "万": 10000}
INTEGER = r"(?:[0-9]{1,9}|[零〇一二两三四五六七八九十百千万]{1,12})"
MONEY = rf"(?:[0-9]{{1,9}}(?:\.[0-9]{{1,2}})?[万千]?|{INTEGER})"
UNLIMITED = r"(?:不限(?:额)?|无上限|没(?:有)?限制|不设上限|不限制)"
FULL = r"(?P<year>[0-9]{4})\s*(?:年|[-./])\s*(?P<month>[0-9]{1,2})\s*(?:月|[-./])\s*(?P<day>[0-9]{1,2})\s*(?:日|号)?"
SHORT = r"(?P<month>[0-9]{1,2})\s*(?P<sep>月|[./-])\s*(?P<day>[0-9]{1,2})\s*(?:日|号)?"
RELATIVE = {"今天": 0, "明天": 1, "后天": 2}
_DATE_PATTERNS = re.sub(r"\(\?P<[^>]+>", "(?:", f"{FULL}|{SHORT}")
DATE_TOKEN = re.compile(rf"(?<![\d.])(?:{_DATE_PATTERNS}|今天|明天|后天)(?![\d.])")
RANGE = re.compile(r"^\s*(?:到|至|—|~|～|–|-)\s*$")


def integer(value):
    if value.isascii():
        return int(value)
    total, section, digit = 0, 0, 0
    for char in value:
        if char in CHINESE:
            digit = CHINESE[char]
        elif char == "万":
            total += (section + digit or 1) * 10000
            section = digit = 0
        else:
            section += (digit or 1) * UNITS[char]
            digit = 0
    return total + section + digit


def amount(value):
    if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?[万千]?", value):
        factor = UNITS.get(value[-1], 1)
        return Decimal(value[:-1] if factor != 1 else value) * factor
    return Decimal(integer(value))


def _valid_date(year, month, day):
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _nearest(month, day, reference):
    # A partial date may next occur in a leap year.
    for year in range(reference.year, min(reference.year + 9, 10000)):
        candidate = _valid_date(year, month, day)
        if candidate and candidate >= reference:
            return candidate
    return None


def _date_options(token, reference):
    token = token.strip()
    if token in RELATIVE:
        return [reference + timedelta(days=RELATIVE[token])], False
    full = re.fullmatch(FULL, token)
    if full:
        candidate = _valid_date(*(int(full[key]) for key in ("year", "month", "day")))
        return ([candidate] if candidate and candidate >= reference else []), False
    short = re.fullmatch(SHORT, token)
    if not short:
        return [], False
    month, day = int(short["month"]), int(short["day"])
    primary = _nearest(month, day, reference)
    alternate = _nearest(day, month, reference) if short["sep"] == "/" and day != month else None
    options = [candidate for candidate in (primary, alternate) if candidate]
    return options, len(options) > 1 or bool(options and (options[0] - reference).days > 183)


def parse_travel_date(value, reference):
    tokens = list(DATE_TOKEN.finditer(value))
    if not tokens:
        return None, None, {"reason": "date_unspecified", "options": []}
    candidates, ambiguous = _date_options(tokens[0][0], reference)
    if len(tokens) == 1 and len(candidates) == 1:
        abbreviated = re.match(r"\s*(?:到|至|—|~|～|–|-)\s*([0-9]{1,2})(?:日|号)", value[tokens[0].end():])
        if abbreviated:
            end = _valid_date(candidates[0].year, candidates[0].month, int(abbreviated[1]))
            if end and end >= candidates[0]:
                days = (end - candidates[0]).days + 1
                if ambiguous:
                    return None, None, {"reason": "date_ambiguous", "options": [candidates[0].isoformat()], "days": days}
                return candidates[0].isoformat(), days, None
            return None, None, {"reason": "date_invalid", "options": []}
    if len(tokens) == 2 and RANGE.fullmatch(value[tokens[0].end():tokens[1].start()]):
        if len(candidates) == 1:
            ends, end_ambiguous = _date_options(tokens[1][0], candidates[0])
            if len(ends) == 1 and not end_ambiguous:
                days = (ends[0] - candidates[0]).days + 1
                if ambiguous:
                    return None, None, {"reason": "date_ambiguous", "options": [candidates[0].isoformat()], "days": days}
                return candidates[0].isoformat(), days, None
        return None, None, {"reason": "date_range_ambiguous", "options": []}
    if len(tokens) != 1:
        options = [day.isoformat() for token in tokens for day in _date_options(token[0], reference)[0]]
        return None, None, {"reason": "date_ambiguous", "options": list(dict.fromkeys(options))}
    if not candidates:
        return None, None, {"reason": "date_invalid", "options": []}
    if ambiguous:
        return None, None, {"reason": "date_ambiguous", "options": [day.isoformat() for day in candidates]}
    return candidates[0].isoformat(), None, None


def _numeric_answer(query, focus, key, unit):
    match = re.search(rf"(?<![0-9.])({INTEGER})\s*(?:{unit})", query)
    if not match and focus == key:
        match = re.fullmatch(rf"\s*({INTEGER})\s*[。！!]?\s*", query)
    return integer(match[1]) if match else None


def _budget_answer(query, focus, proposed):
    text = proposed if proposed and proposed in query else query
    per = re.search(rf"(?:人均|每人|一人)(?:预算)?[约为是：:\s]*({MONEY})", text)
    if not per and text != query:
        per = re.search(rf"(?:人均|每人)(?:预算)?[约为是：:\s]*({MONEY})", query)
    if per:
        return "per_person", amount(per[1])
    explicit = re.search(rf"(?:总预算|预算|总共|整趟|总花费)(?:控制在|不超过|大概|合计|为|是|约|[：:\s])*({UNLIMITED}|{MONEY})", text)
    standalone = re.fullmatch(rf"\s*({UNLIMITED}|{MONEY})\s*(元|块(?:钱)?)?(?:左右|以内)?[。！!]?\s*", text)
    budget = explicit or (standalone if standalone and (focus == "budget_total" or standalone[2]
              or re.fullmatch(UNLIMITED, standalone[1]) or "预算" in query) else None)
    if budget:
        if re.fullmatch(UNLIMITED, budget[1]):
            return "unlimited", None
        return "total", amount(budget[1])
    if (focus == "budget_total" or "预算" in query) and re.search(r"都行|随便|随意|还没定|不确定", text):
        return "ambiguous", None
    return None, None


def _party_answer(query, focus, proposed, proposed_count=None):
    names = {"成人": "adults", "成年人": "adults", "大人": "adults", "大": "adults",
             "儿童": "children", "孩子": "children", "小孩": "children", "小": "children",
             "老人": "elderly", "老年人": "elderly"}
    parts = re.findall(rf"({INTEGER})\s*(?:位|个|名)?\s*({'|'.join(names)})", query)
    party = {}
    for number, label in parts:
        party[names[label]] = integer(number)
    if not party and proposed and re.search(r"成人|大人|孩子|小孩|儿童|老人", query):
        mentioned = {integer(token) for token in re.findall(INTEGER, query)}
        if all(not number or number in mentioned for number in proposed.model_dump().values()):
            party = proposed.model_dump()
    if re.search(r"独自|一个人|我自己去", query):
        return 1, party
    # Explicit tally takes precedence over a number that is part of a composition.
    total = _numeric_answer(query, focus, "traveler_count", r"人(?:出行|同行)?(?![均/])|个人(?!均)")
    if total is None:
        explicit = re.search(rf"(?:人数(?:为|是)?|共计?|一共|总共|合计)\s*({INTEGER})(?![0-9])", query)
        if explicit:
            total = integer(explicit[1])
        elif proposed_count and not party and re.search(r"(?:位|名)(?:游客|旅客|同行|出行)|人数", query):
            if proposed_count in {integer(token) for token in re.findall(INTEGER, query)}:
                total = proposed_count
    return total, party


def empty_state(start=1):
    return {"facts": {}, "pending": {}, "focus": None, "segment_start_turn": start, "recent": []}


def _city_evidence(query, value):
    name = (value or "").removesuffix("市")
    return bool(name and name in query)


CITY_FIELDS = ("departure_city", "destination")
_CITY_QUESTIONS = {
    "departure_city": r"(?:从|在)(?:哪(?:儿|里|(?:个|座)?(?:城市|地方))?|什么地方)(?:来|出发|启程)"
                      r"|(?:出发地|出发城市)(?:.{0,10}(?:哪|什么)|[呢呀吗]?[？?])",
    "destination": r"(?:去|到|前往)(?:哪(?:儿|里|(?:个|座)?(?:城市|地方))?|什么地方)"
                   r"|(?:目的地|目的城市)(?:.{0,10}(?:哪|什么)|[呢呀吗]?[？?])",
}
_OTHER_QUESTIONS = {
    "days": r"几天|多少天|天数",
    "travel_time": r"哪天|哪日|何时|什么时候|日期",
    "traveler_count": r"几[个人位]|多少人|人数",
    "budget_total": r"预算|花费",
}


def city_question_field(message):
    """Recover a single clear city question from the text the traveler saw."""
    questions = [clause for clause in re.split(r"(?<=[？?。！!\n])", message)
                 if re.search(r"[？?]|请问|想知道|想确认|告诉我", clause)]
    matches = [field for field, pattern in _CITY_QUESTIONS.items()
               if any(re.search(pattern, clause) for clause in questions)]
    return matches[0] if len(matches) == 1 else None


def reply_focus(message, reported):
    city = city_question_field(message)
    other = _OTHER_QUESTIONS.get(reported)
    if city and (other is None or not re.search(other, message)):
        return city
    return reported


def question_focus(state, query):
    if "city_role" in state["pending"]:
        return None
    if _city_short_text(query) is None:
        return state["focus"]
    for entry in reversed(state["recent"]):
        if entry["role"] == "assistant":
            return city_question_field(entry["content"]) or state["focus"]
    return state["focus"]


def _city_short_text(query):
    short = re.fullmatch(r"(?:是\s*)?([\u3400-\u9fff·]{2,16})[。！!，,\s]*", query.strip())
    if short is None or re.fullmatch(INTEGER, short[1]):
        return None
    if re.search(r"出发|启程|目的地|不(?:是|去|从)|^从|^去|^到|(?:改|换)(?:去|到|成|为)", short[1]):
        return None
    return short[1]


def contextual_city_answer(query, proposal, focus):
    """Use a model-identified place only when it covers the complete short answer."""
    if focus not in CITY_FIELDS or not (raw_name := _city_short_text(query)):
        return None
    for field in CITY_FIELDS:
        candidate = getattr(proposal.changes, field)
        if candidate and candidate.removesuffix("市") == raw_name.removesuffix("市"):
            return {focus: raw_name}
    return None


def pending_city_answer(state, query):
    city = state["pending"].get("city_role", {}).get("city")
    stated_role = re.fullmatch(r"(?:是\s*)?(出发地|目的地)[。！!，,\s]*", query)
    if city and stated_role:
        field = "departure_city" if stated_role[1] == "出发地" else "destination"
        return {field: city}
    return None


_CITY_ROLE_CUES = {
    "departure_city": (
        r"(?:从|由|出发地(?:点|城市)?\s*(?:是|为|改成|改为|换成|换为|[:：])?)\s*$",
        r"^\s*(?:出发|启程|动身|(?:是|作为)出发地)",
    ),
    "destination": (
        r"(?:去|到|前往|飞往|抵达|回)(?:一?趟|一下)?\s*$"
        r"|目的地\s*(?:是|为|改成|改为|换成|换为|[:：])?\s*$",
        r"^\s*(?:是|作为)目的地",
    ),
}


def _city_roles(query, city):
    roles = set()
    for mention in re.finditer(re.escape(city.removesuffix("市")) + r"市?", query):
        before, after = query[:mention.start()], query[mention.end():]
        for field, (prefix, suffix) in _CITY_ROLE_CUES.items():
            if re.search(prefix, before) or re.match(suffix, after):
                roles.add(field)
        if re.search(r"在\s*$", before) and re.match(rf"\s*(?:{INTEGER}\s*天\s*)?(?:玩|旅游|旅行|逛|游览|度假)", after):
            roles.add("destination")
    return roles


def _city_updates(query, proposal, city_answer):
    if city_answer:
        return city_answer, set()
    updates, ambiguous = {}, set()
    if _city_evidence(query, proposal.ambiguous_city):
        ambiguous.add(proposal.ambiguous_city.removesuffix("市"))
    for field in CITY_FIELDS:
        city = getattr(proposal.changes, field)
        if not _city_evidence(query, city) or city.removesuffix("市") in ambiguous:
            continue
        roles = _city_roles(query, city)
        if field in roles:
            updates[field] = city
        elif len(roles) == 1:
            updates.setdefault(next(iter(roles)), city)
        else:
            ambiguous.add(city.removesuffix("市"))
    return updates, ambiguous


def legacy_state(prior, history, turn, reference):
    """Read only values supported by user messages from an unmigrated session."""
    state = empty_state(max(1, turn - sum(row.get("role") == "user" for row in history)))
    facts = state["facts"]
    for index, row in enumerate(history):
        if row["role"] != "user":
            continue
        query = row["content"]
        previous = history[index - 1]["content"] if index and history[index - 1]["role"] != "user" else ""
        focus = next((key for key, label in LABELS.items() if label in previous), None)
        for field in CITY_FIELDS:
            value = prior.get(field)
            if (isinstance(value, str) and len(value) <= 160 and _city_evidence(query, value)
                    and (field in _city_roles(query, value)
                         or (city_question_field(previous) == field and _city_short_text(query) == value))):
                facts[field] = value
        if days := _numeric_answer(query, focus, "days", r"天|日游"):
            facts["days"] = days
        days_date = prior.get("travel_time")
        if isinstance(days_date, str) and days_date in query and re.fullmatch(FULL, days_date):
            actual, _, _ = parse_travel_date(days_date, reference)
            if actual:
                facts["travel_time"] = actual
        total, party = _party_answer(query, focus, None)
        _apply_party(facts, state["pending"], total, party)
        kind, budget = _budget_answer(query, focus, None)
        _apply_budget(facts, state["pending"], kind, budget)
    # Stored legacy replies are history for the client. Only supported facts enter the new model.
    return state


def _clear_fact(facts, pending, key):
    facts.pop(key, None)
    pending.pop(key, None)
    if key == "traveler_count":
        facts.pop("party", None)
    if key == "budget_total":
        facts.pop("budget_kind", None)


def _apply_party(facts, pending, count, party):
    if not count and not party:
        return
    _clear_fact(facts, pending, "traveler_count")
    if party:
        breakdown = {key: party.get(key, 0) for key in ("adults", "children", "elderly")}
        total = sum(breakdown.values())
        if total < 1 or (count and total != count):
            pending["traveler_count"] = {"reason": "party_mismatch", "options": list(dict.fromkeys(
                value for value in (count, total) if value and value > 0
            ))}
            return
        facts["party"] = breakdown
        count = total
    if count > 0:
        facts["traveler_count"] = count


def _apply_budget(facts, pending, kind, budget):
    if not kind:
        if pending.get("budget_total", {}).get("reason") == "per_person_requires_count" and facts.get("traveler_count"):
            _apply_budget(facts, pending, "per_person", Decimal(str(pending["budget_total"]["amount"])))
        return
    _clear_fact(facts, pending, "budget_total")
    if kind == "unlimited":
        facts["budget_kind"] = "unlimited"
        return
    if kind == "ambiguous":
        pending["budget_total"] = {"reason": "budget_ambiguous", "options": []}
        return
    if kind == "per_person" and budget > 0:
        if not facts.get("traveler_count"):
            pending["budget_total"] = {"reason": "per_person_requires_count", "amount": float(budget)}
            return
        budget *= facts["traveler_count"]
    if budget <= 0:
        pending["budget_total"] = {"reason": "budget_ambiguous", "options": []}
        return
    facts.update(budget_kind="amount", budget_total=float(budget))


def _date_evidence(query, proposed, focus):
    tokens = list(DATE_TOKEN.finditer(query))
    tokens = [token for token in tokens if token[0] not in RELATIVE
              or re.fullmatch(r"\s*(?:今天|明天|后天)[。！!]?\s*", query)
              or re.search(r"出发|启程|出行|改到|日期|到|至", query[max(0, token.start() - 6):token.end() + 5])]
    if tokens and re.match(r"\s*(?:到|至|—|~|～|–|-)\s*[0-9]{1,2}(?:日|号)", query[tokens[-1].end():]):
        return query[tokens[0].start():]
    if len(tokens) == 2 and RANGE.fullmatch(query[tokens[0].end():tokens[1].start()]):
        return query[tokens[0].start():tokens[1].end()]
    if len(tokens) == 1:
        before, after = query[:tokens[0].start()], query[tokens[0].end():]
        arrival_or_return = (re.match(r"\s*(?:返程|回来|抵达|飞抵|到达|回[家去])", after)
                             or re.search(r"(?:返程|抵达|飞抵|到达)\s*$", before))
        if arrival_or_return and not re.search(r"出发|启程", query):
            return None
    if proposed and proposed in query and (proposed not in RELATIVE or tokens):
        return proposed
    has_date_context = focus == "travel_time" or bool(re.search(r"日期|出发|改到|启程|明天|后天|月|年", query))
    currency = re.search(r"预算|人均|[元块]", query)
    if tokens and (has_date_context or (not currency and re.fullmatch(rf"\s*{DATE_TOKEN.pattern}\s*[。！!]?\s*", query))):
        left, right = tokens[0].start(), tokens[-1].end()
        return query[left:right]
    if has_date_context and re.search(r"季|寒假|暑假|周末|下周|下个月|不确定|待定", query):
        return query
    return None


_INHERIT_TERMS = {
    "departure_city": "出发地|出发城市|哪里出发", "destination": "目的地|去哪|城市",
    "travel_time": "日期|时间|哪天出发", "days": "天数|玩几天|时长",
    "traveler_count": "人数|几人|几个人", "budget_total": "预算|花费",
    "pace": "节奏", "preferences": "偏好|喜好", "special_requirements": "要求|限制",
    "flight_arrival": "接机|航班|机场",
}


def _resolve_pending(facts, pending, proposal):
    for field in tuple(pending):
        if proposal.focus and field != proposal.focus:
            continue
        item = pending[field]
        if field == "intent":
            if proposal.intent == "dismiss":
                pending.pop(field)
            continue
        if proposal.intent == "dismiss":
            pending.pop(field)
            if "previous" in item:
                facts[field] = item["previous"]
        elif len(item.get("options", [])) == 1:
            facts[field] = item["options"][0]
            if field == "travel_time" and item.get("days"):
                facts["days"] = item["days"]
            pending.pop(field)


def apply_proposal(state, proposal, query, turn, reference, *, city_answer=None):
    facts, pending, focus = dict(state["facts"]), dict(state["pending"]), state["focus"]
    start = state["segment_start_turn"]
    restart = proposal.intent == "restart"
    if restart:
        keep = {field for field in proposal.inherit if re.search(
            rf"(?:{_INHERIT_TERMS[field]})[^，。；]{{0,8}}(?:照旧|不变|一样|相同|保留)"
            rf"|(?:保留|沿用|继承)[^，。；]{{0,8}}(?:{_INHERIT_TERMS[field]})", query
        )}
        if "traveler_count" in keep:
            keep.add("party")
        if "budget_total" in keep:
            keep.add("budget_kind")
        facts = {key: value for key, value in facts.items() if key in keep}
        pending, focus, start = {}, None, turn
    if proposal.intent == "uncertain":
        return {**state, "pending": {**pending, "intent": {"reason": "adjust_or_restart"}}, "focus": None}
    if proposal.intent in ("confirm", "dismiss") and "city_role" not in pending:
        _resolve_pending(facts, pending, proposal)
        if re.search(r"(?:继续|调整|改改|还是)(?:当前|现在的|这)(?:一)?趟", query):
            pending.pop("intent", None)
    if proposal.intent == "chat" and not proposal.ambiguous_city:
        return state
    patch = proposal.changes
    cities, ambiguous = _city_updates(query, proposal, city_answer)
    if pending.get("intent") and proposal.intent == "update" and not ambiguous and (
        patch.model_fields_set or proposal.clear or re.search(r"这趟|当前|继续|调整|修改", query)
    ):
        pending.pop("intent")
    if re.search(r"取消|去掉|撤回|清[空除]|忘掉|删掉|不要|不用|未定|不确定", query):
        for field in proposal.clear:
            _clear_fact(facts, pending, field)
    facts.update(cities)
    pending_city = pending.get("city_role", {}).get("city")
    if ambiguous:
        pending["city_role"] = {"reason": "city_role_ambiguous", "city": next(iter(ambiguous)) if len(ambiguous) == 1 else None}
    elif len(cities) == 2 or any(city.removesuffix("市") == pending_city for city in cities.values()):
        pending.pop("city_role", None)
    duration = _numeric_answer(query, focus, "days", r"天(?!后)|日游")
    if duration is None and patch.days and re.search(r"天数|[0-9一二三四五六七八九十两]+\s*日(?!出发|到|至)", query):
        if patch.days in {integer(token) for token in re.findall(INTEGER, query)}:
            duration = patch.days
    if duration:
        facts["days"] = duration
        pending.pop("days", None)
        conflict = pending.get("travel_time", {})
        if conflict.get("reason") == "duration_mismatch" and duration == conflict["days"]:
            facts["travel_time"] = conflict["date"]
            pending.pop("travel_time")
    previous_date = facts.get("travel_time") or pending.get("travel_time", {}).get("previous")
    if date_text := _date_evidence(query, patch.date_text, focus):
        day, range_days, unresolved = parse_travel_date(date_text, reference)
        declared_days = facts.get("days")
        if range_days and declared_days and range_days != declared_days:
            unresolved = {"reason": "duration_mismatch", "options": [], "date": day, "days": range_days,
                          "said_days": declared_days}
        if unresolved:
            facts.pop("travel_time", None)
            pending["travel_time"] = {**unresolved, **({"previous": previous_date} if previous_date else {})}
        else:
            facts["travel_time"] = day
            pending.pop("travel_time", None)
            if range_days:
                facts["days"] = range_days
    count, party = _party_answer(query, focus, patch.party, patch.traveler_count)
    _apply_party(facts, pending, count, party)
    _apply_budget(facts, pending, *_budget_answer(query, focus, patch.budget_text))
    for field in ("preferences", "special_requirements", "pace"):
        value = getattr(patch, field)
        if value is not None:
            # Merge additions within the same trip. Explicit replacements/clears are handled separately.
            if isinstance(value, list) and field in facts and not re.search(r"只要|只想|改为|改成|换成", query):
                value = list(dict.fromkeys([*facts[field], *value]))[:12]
            facts[field] = value
    if arrival := explicit_arrival(query):
        facts["flight_arrival"] = arrival
    return {"facts": facts, "pending": pending, "focus": focus, "segment_start_turn": start,
            "recent": [] if restart else state["recent"]}


def missing_fields(facts):
    return [field for field in CORE if (not facts.get(field) if field != "budget_total" else not facts.get("budget_kind"))]


def display_date(iso):
    day = date.fromisoformat(iso)
    return f"{day.year}年{day.month}月{day.day}日"


def planning_summary(facts):
    budget = f"人民币 {facts['budget_total']:g} 元" if facts["budget_kind"] == "amount" else "不限"
    rows = [f"从{facts['departure_city']}到{facts['destination']}",
            f"{display_date(facts['travel_time'])}出发", f"游玩 {facts['days']} 天",
            f"共 {facts['traveler_count']} 人", f"整趟预算 {budget}"]
    if party := facts.get("party"):
        rows.append("、".join(f"{party[key]} 位{label}" for key, label in (
            ("adults", "成人"), ("children", "儿童"), ("elderly", "老人")) if party[key]))
    for field in ("preferences", "special_requirements"):
        if facts.get(field):
            rows.append(f"{LABELS[field]} {'、'.join(facts[field])}")
    if pace := facts.get("pace"):
        label = {"relaxed": "轻松", "moderate": "适中", "intensive": "紧凑"}[pace]
        rows.append(f"节奏 {label}")
    if (arrival := facts.get("flight_arrival")) and arrival.get("mode") == "flight":
        rows.append("乘机到达" + " ".join(arrival[key] for key in ("pickup", "start_time", "dropoff") if arrival.get(key)))
    return "，".join(rows)


def planning_input(facts):
    result = {key: facts[key] for key in (
        "departure_city", "destination", "days", "travel_time", "preferences", "special_requirements", "pace", "flight_arrival",
    ) if key in facts}
    return {**result, **facts.get("party", {"adults": facts["traveler_count"], "children": 0, "elderly": 0}),
            "budget_total": facts.get("budget_total", 0)}
