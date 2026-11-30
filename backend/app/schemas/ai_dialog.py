from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

CoreField = Literal["departure_city", "destination", "travel_time", "days", "traveler_count", "budget_total"]
FactField = Literal[
    "departure_city", "destination", "travel_time", "days", "traveler_count", "budget_total",
    "pace", "preferences", "special_requirements", "flight_arrival",
]
Pace = Literal["relaxed", "moderate", "intensive"]
StyleText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]


class DialogConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: Literal[2] = 2
    tone: StyleText = "自然亲切"
    service_style: StyleText = "简洁，优先回应游客当前关心的问题"
    optional_topics: list[StyleText] = Field(default_factory=list, max_length=10)

    @field_validator("tone", "service_style", "optional_topics")
    @classmethod
    def plain_text(cls, value):
        texts = value if isinstance(value, list) else [value]
        if any(any(char in text for char in "<>{}") for text in texts):
            raise ValueError("请填写纯文本")
        return value

    @classmethod
    def from_storage(cls, config):
        return cls.model_validate(config) if config.get("schema_version") == 2 else cls()


INITIAL_DIALOG = DialogConfig()


class DialogRevision(BaseModel):
    expected_revision: int = Field(ge=1, strict=True)


class SaveDialog(DialogRevision):
    config: DialogConfig

    @field_validator("config", mode="before")
    @classmethod
    def require_new_editor(cls, value):
        if not isinstance(value, dict) or value.get("schema_version") != 2:
            raise ValueError("请升级对话配置页面后再保存")
        return value


class TrialDialog(DialogRevision):
    query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
    continuation: str | None = Field(None, max_length=64000)


class DialogRef(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    thread_id: Annotated[str, StringConstraints(min_length=1, max_length=128)]
    turn: int = Field(ge=1)


class Party(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    adults: int = Field(default=0, ge=0)
    children: int = Field(default=0, ge=0)
    elderly: int = Field(default=0, ge=0)

    @property
    def total(self):
        return self.adults + self.children + self.elderly


class ProposedFacts(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    departure_city: StyleText | None = None
    destination: StyleText | None = None
    date_text: StyleText | None = None
    days: int | None = Field(None, ge=1)
    traveler_count: int | None = Field(None, ge=1)
    party: Party | None = None
    budget_text: StyleText | None = None
    pace: Pace | None = None
    preferences: list[StyleText] | None = Field(None, max_length=12)
    special_requirements: list[StyleText] | None = Field(None, max_length=12)


class DialogProposal(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    intent: Literal["update", "chat", "restart", "uncertain", "confirm", "dismiss"]
    changes: ProposedFacts = Field(default_factory=ProposedFacts)
    clear: list[FactField] = Field(default_factory=list, max_length=10)
    inherit: list[FactField] = Field(default_factory=list, max_length=10)
    focus: CoreField | None = None
    ambiguous_city: StyleText | None = None

    @model_validator(mode="after")
    def explicit_inheritance(self):
        if self.inherit and self.intent != "restart":
            raise ValueError("inherit is only available when restarting a trip")
        return self
