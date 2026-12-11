import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class Principal:
    client_id: str
    account_id: str


@dataclass(frozen=True)
class Settings:
    db_path: Path = ROOT / "var/agent.sqlite"
    statement_path: Path = ROOT / "data/sample_statement.csv"
    trace_path: Path = ROOT / "var/trace.jsonl"
    provider: str = "gigachat"
    model: str = "GigaChat-2-Pro"
    credentials: str = field(default="", repr=False)
    scope: str = "GIGACHAT_API_PERS"
    ca_bundle: str | None = None
    tokens: dict[str, Principal] = field(default_factory=dict, repr=False)
    max_steps: int = 6
    max_tool_calls: int = 8
    token_budget: int = 30000
    context_budget: int = 8000
    output_tokens: int = 900
    request_timeout: float = 45
    model_timeout: float = 15
    action_ttl: int = 600
    rate_limit: int = 10
    profile: str = "default"
    fault_tool: str = ""

    def __post_init__(self):
        if self.provider not in {"gigachat", "stub"}:
            raise ValueError("LLM_PROVIDER: gigachat или stub")
        if not self.tokens:
            raise ValueError("Задайте AUTH_TOKENS в .env по .env.example")
        if any(not t or not p.client_id or not p.account_id for t, p in self.tokens.items()):
            raise ValueError("Некорректный AUTH_TOKENS")
        if min(self.max_steps, self.max_tool_calls, self.output_tokens, self.action_ttl, self.rate_limit) < 1:
            raise ValueError("Лимиты должны быть положительными")
        if self.token_budget <= self.output_tokens or self.context_budget < 256:
            raise ValueError("Недостаточный бюджет токенов")
        if min(self.request_timeout, self.model_timeout) <= 0:
            raise ValueError("Таймауты должны быть положительными")
        if self.profile not in {"default", "test"}:
            raise ValueError("APP_PROFILE: default или test")
        if self.fault_tool and self.profile != "test":
            raise ValueError("TEST_TIMEOUT_TOOL доступен только в APP_PROFILE=test")

    @classmethod
    def from_env(cls):
        load_dotenv(ROOT / ".env")
        env = os.environ
        raw = json.loads(env.get("AUTH_TOKENS", "{}"))
        tokens = {key: Principal(**value) for key, value in raw.items()}
        return cls(
            db_path=Path(env.get("DB_PATH", str(ROOT / "var/agent.sqlite"))),
            statement_path=Path(env.get("STATEMENT_PATH", str(ROOT / "data/sample_statement.csv"))),
            trace_path=Path(env.get("TRACE_PATH", str(ROOT / "var/trace.jsonl"))),
            provider=env.get("LLM_PROVIDER", "gigachat"),
            model=env.get("LLM_MODEL", "GigaChat-2-Pro"),
            credentials=env.get("GIGACHAT_CREDENTIALS", ""),
            scope=env.get("GIGACHAT_SCOPE", "GIGACHAT_API_PERS"),
            ca_bundle=env.get("GIGACHAT_CA_BUNDLE_FILE") or None,
            tokens=tokens,
            max_steps=int(env.get("MAX_STEPS", "6")),
            max_tool_calls=int(env.get("MAX_TOOL_CALLS", "8")),
            token_budget=int(env.get("TOKEN_BUDGET", "30000")),
            context_budget=int(env.get("CONTEXT_BUDGET", "8000")),
            output_tokens=int(env.get("OUTPUT_TOKENS", "900")),
            request_timeout=float(env.get("REQUEST_TIMEOUT", "45")),
            model_timeout=float(env.get("MODEL_TIMEOUT", "15")),
            action_ttl=int(env.get("ACTION_TTL", "600")),
            rate_limit=int(env.get("RATE_LIMIT", "10")),
            profile=env.get("APP_PROFILE", "default"),
            fault_tool=env.get("TEST_TIMEOUT_TOOL", ""),
        )
