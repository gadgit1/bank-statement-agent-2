import secrets
import threading
import time
from collections import defaultdict, deque
from typing import Annotated
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from .config import Settings
from .engine import Engine
from .llm import GigaChatLLM, StubLLM
from .models import AppError, Decision, Message
from .store import Store
from .trace import Trace


def create_app(settings=None, provider=None):
    settings = settings or Settings.from_env()
    store = Store(settings.db_path)
    provider = provider or (GigaChatLLM(settings) if settings.provider == "gigachat" else StubLLM())
    engine = Engine(settings, store, provider, Trace(settings.trace_path))
    app = FastAPI(title="Bank Statement Agent", version="2.0.0", description="Анализ синтетической банковской выписки")
    app.state.engine, app.state.store, app.state.settings = engine, store, settings
    buckets, rate_lock = defaultdict(deque), threading.Lock()

    @app.middleware("http")
    async def request_id(request, call_next):
        request.state.request_id = "r_" + uuid4().hex
        response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.request_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.exception_handler(AppError)
    async def app_error(request, exc):
        headers = {"Retry-After": "60"} if exc.status == 429 else {}
        if exc.status == 401:
            headers["WWW-Authenticate"] = "Bearer"
        return JSONResponse(
            {"status": "error", "code": exc.code, "message": exc.message, "request_id": request.state.request_id},
            status_code=exc.status,
            headers=headers,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        fields = [".".join(str(p) for p in error["loc"]) for error in exc.errors()]
        return JSONResponse(
            {
                "status": "error",
                "code": "validation",
                "message": "Некорректные поля запроса",
                "fields": fields,
                "request_id": request.state.request_id,
            },
            status_code=422,
        )

    @app.exception_handler(Exception)
    async def unexpected_error(request, exc):
        return JSONResponse(
            {
                "status": "error",
                "code": "internal",
                "message": "Внутренняя ошибка сервиса",
                "request_id": request.state.request_id,
            },
            status_code=500,
        )

    def auth(authorization: Annotated[str | None, Header()] = None):
        token = authorization[7:] if authorization and authorization.startswith("Bearer ") else ""
        principal = next((p for key, p in settings.tokens.items() if secrets.compare_digest(key, token)), None)
        if principal is None:
            raise AppError("unauthorized", "Требуется действующий Bearer-токен", 401)
        with rate_lock:
            queue = buckets[principal.client_id]
            current = time.monotonic()
            while queue and queue[0] <= current - 60:
                queue.popleft()
            if len(queue) >= settings.rate_limit:
                raise AppError("rate_limit", "Слишком много запросов. Повторите через минуту", 429)
            queue.append(current)
        return principal

    def key(idempotency_key: Annotated[str, Header(min_length=1, max_length=128)]):
        return idempotency_key

    @app.get("/health")
    def health():
        return {
            "status": "ok",
            "provider": settings.provider,
            "model": settings.model,
            "model_configured": settings.provider == "stub" or bool(settings.credentials),
        }

    @app.post("/sessions", status_code=201)
    def create_session(principal=Depends(auth)):
        state = store.create(principal)
        return {"session_id": state.session_id}

    @app.get("/sessions/{sid}")
    def get_state(sid: str, principal=Depends(auth)):
        state = store.load(sid, principal)
        return {
            "session_id": sid,
            "version": state.version,
            "status": "needs_confirmation"
            if state.pending
            else "running"
            if state.run and state.run.phase == "running"
            else "ready",
            "messages": state.messages,
            "pending": state.pending.model_dump() if state.pending else None,
            "flagged": store.flags(principal.client_id),
            "actions": store.actions(state),
            "last_result": state.last_result,
            "run": state.run.model_dump(exclude={"key", "digest"}) if state.run else None,
        }

    @app.post("/sessions/{sid}/messages")
    def send_message(sid: str, body: Message, request: Request, principal=Depends(auth), idem=Depends(key)):
        if not body.text.strip():
            raise AppError("validation", "Сообщение не может быть пустым", 422)
        status, response = engine.message(sid, principal, body, idem, request.state.request_id)
        return JSONResponse(response, status_code=status)

    @app.post("/sessions/{sid}/confirm")
    def confirm(sid: str, body: Decision, request: Request, principal=Depends(auth), idem=Depends(key)):
        status, response = engine.confirm(sid, principal, body, idem, request.state.request_id)
        return JSONResponse(response, status_code=status)

    return app
