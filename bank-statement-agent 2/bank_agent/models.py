from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Message(StrictModel):
    text: str = Field(min_length=1, max_length=2000)
    action_intent: Literal["flag_subscription"] | None = None


class Decision(StrictModel):
    action_id: str = Field(min_length=1, max_length=80)
    decision: Literal["approve", "reject"]


class Pending(StrictModel):
    action_id: str
    tool: Literal["flag_subscription"] = "flag_subscription"
    args: dict[str, str]
    client_id: str
    created_at: str
    expires_at: str
    card: dict[str, Any]


class Run(StrictModel):
    key: str
    digest: str
    request_id: str
    phase: Literal["running", "finished"] = "running"
    steps: int = 0
    calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    usage_estimated: bool = False
    charged_tokens: int = 0
    reserved_tokens: int = 0
    started_at: str
    deadline_at: str
    allowed: list[str]
    facts: list[dict] = Field(default_factory=list)
    events: list[dict] = Field(default_factory=list)
    recent_calls: list[str] = Field(default_factory=list)


class State(StrictModel):
    session_id: str
    client_id: str
    account_id: str
    created_at: str
    updated_at: str
    version: int = 0
    messages: list[dict] = Field(default_factory=list)
    pending: Pending | None = None
    run: Run | None = None
    last_result: dict | None = None


class AppError(Exception):
    def __init__(self, code: str, message: str, status: int = 409):
        self.code, self.message, self.status = code, message, status
        super().__init__(code)
