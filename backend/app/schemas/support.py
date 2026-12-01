"""Public and operator contracts for tickets and personal messages."""

from datetime import datetime, timezone
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, Field, StrictBool

from app.schemas.admin_resources import ResourceBody, ResourcePage

MessageCode = Literal["trip.confirmed", "ticket.created", "ticket.closed"]
MessageTarget = Literal["trip_confirmation", "admin_ticket", "tourist_ticket"]
TicketCategory = Literal["inquiry", "complaint", "suggestion"]
TicketStatus = Literal["new", "processing", "closed"]
TicketPriority = Literal["low", "normal", "high"]
# 游客端只区分「待办理」（未结单）与「已办结」，新单和已接单都算待办理。
TicketStatusGroup = Literal["pending", "closed"]
AssistantRole = Literal["user", "assistant"]


def _utc_timestamp(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


UtcTimestamp = Annotated[datetime, AfterValidator(_utc_timestamp)]


class ExpectedRevision(ResourceBody):
    expected_revision: int = Field(strict=True, ge=1)


class ChangeMessageSetting(ExpectedRevision):
    enabled: StrictBool


class MessageSettingView(BaseModel):
    code: MessageCode
    name: str
    trigger: str
    audience: str
    channel: Literal["in_app"] = "in_app"
    enabled: bool
    revision: int
    updated_by: str | None
    updated_by_name: str | None
    updated_at: UtcTimestamp | None


class ConfirmationSummary(BaseModel):
    trip_id: str
    title: str
    version: int
    confirmed_at: UtcTimestamp
    member_id: str = ""
    username: str = ""
    destination: str = ""
    duration_days: int = 0
    total_budget_cny: float = 0.0
    travelers: dict | None = None
    current_version: int | None = None
    modified_after_confirm: bool = False


class InboxMessage(BaseModel):
    id: str
    code: MessageCode
    title: str
    body: str
    target_type: MessageTarget
    target_id: str
    target_version: int | None
    sent_at: UtcTimestamp
    read_at: UtcTimestamp | None


class InboxMessageDetail(InboxMessage):
    confirmation: ConfirmationSummary | None = None


class UnreadCount(BaseModel):
    unread_count: int


class ReadMessage(UnreadCount):
    message: InboxMessageDetail


class SubmitTicket(ResourceBody):
    category: TicketCategory
    subject: str = Field(min_length=1, max_length=100)
    content: str = Field(min_length=1, max_length=4000)
    # 可选：把工单关联到自己的某一笔已支付订单。
    order_id: Annotated[str | None, Field(max_length=36)] = None


class CloseTicket(ExpectedRevision):
    result: str = Field(min_length=1, max_length=4000)


class ChangePriority(ExpectedRevision):
    priority: TicketPriority


class TicketSummary(BaseModel, from_attributes=True):
    id: str
    number: str
    category: TicketCategory
    subject: str
    status: TicketStatus
    status_label: str
    created_at: UtcTimestamp
    updated_at: UtcTimestamp


class TicketHandlingView(BaseModel, from_attributes=True):
    round: int
    result: str | None
    completed_at: UtcTimestamp | None


class TicketDetail(TicketSummary):
    content: str
    order_id: str | None = None
    order_no: str | None = None
    handlings: list[TicketHandlingView]


class AccountLabel(BaseModel):
    id: str
    username: str


class AdminTicketSummary(TicketSummary):
    priority: TicketPriority
    revision: int
    submitter: AccountLabel
    assignee: AccountLabel | None


class AdminTicketHandling(TicketHandlingView):
    handler_id: str
    handler_name: str
    claimed_at: UtcTimestamp
    completed_by: str | None


class AdminTicketDetail(AdminTicketSummary):
    content: str
    order_id: str | None
    handlings: list[AdminTicketHandling]


class AdminTicketPage(ResourcePage[AdminTicketSummary]):
    assignees: list[AccountLabel]

class SupportOrder(BaseModel):
    """客服中心里可关联的订单摘要（只给已支付订单）。"""

    id: str
    order_no: str
    status: str
    status_label: str
    fund_status: str
    total_yuan: float
    created_at: UtcTimestamp


class SupportOrderList(BaseModel):
    items: list[SupportOrder]


class AssistantTurn(BaseModel):
    role: AssistantRole
    content: Annotated[str, Field(min_length=1, max_length=2000)]


class AssistantRequest(BaseModel):
    message: Annotated[str, Field(min_length=1, max_length=2000)]
    history: Annotated[list[AssistantTurn], Field(max_length=10)] = Field(default_factory=list)
    order_id: Annotated[str | None, Field(max_length=36)] = None


class AssistantReply(BaseModel):
    reply: str
    degraded: bool = False
    order: SupportOrder | None = None
    suggestions: list[str] = Field(default_factory=list)