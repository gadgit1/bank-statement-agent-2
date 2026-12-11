import json
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from uuid import uuid4

from .models import AppError, Pending, Run
from .policies import SUSPICIOUS, as_data, build_context, check_answer, fallback, label, token_estimate
from .store import digest, now, stamp
from .tools import READ_TOOLS, ToolFault, read_tool, resolve_subscription, schemas, validate


class Engine:
    def __init__(self, settings, store, provider, trace):
        self.settings, self.store, self.provider, self.trace = settings, store, provider, trace
        self.registry = {}
        self.registry_lock = threading.Lock()

    @contextmanager
    def guard(self, sid):
        with self.registry_lock:
            entry = self.registry.setdefault(sid, [threading.Lock(), 0])
            entry[1] += 1
        acquired = entry[0].acquire(blocking=False)
        try:
            if not acquired:
                raise AppError("session_busy", "В диалоге уже выполняется запрос")
            yield
        finally:
            if acquired:
                entry[0].release()
            with self.registry_lock:
                entry[1] -= 1
                if entry[1] == 0:
                    del self.registry[sid]

    def event(self, state, event, **data):
        if state.run:
            state.run.events.append({"event": event, **data})
        self.trace.write(state, event, **data)

    def message(self, sid, principal, message, key, request_id):
        scope = sid + "/messages"
        body_hash = digest(message.model_dump())
        with self.guard(sid):
            state = self.store.load(sid, principal)
            cached = self.store.cached(state.client_id, scope, key, body_hash)
            if cached:
                return cached
            if state.pending:
                if state.run and state.run.key == key and state.run.digest == body_hash:
                    response = {
                        "status": "needs_confirmation",
                        "text": "Проверьте карточку. Пометка будет сохранена только после отдельного confirm.",
                        "action": state.pending.model_dump(),
                        "request_id": state.run.request_id,
                    }
                    if not state.messages or state.messages[-1]["role"] != "assistant":
                        state.messages.append({"role": "assistant", "content": response["text"]})
                    self.store.finish(state, scope, key, body_hash, 200, response)
                    return 200, response
                raise AppError("confirmation_pending", "Подтвердите или отклоните текущую карточку")
            if state.run and state.run.phase == "running":
                if state.run.key != key:
                    raise AppError("unfinished_request", "Повторите незавершённый запрос с исходным Idempotency-Key")
                if state.run.digest != body_hash:
                    raise AppError("idempotency_conflict", "Этот ключ уже использован для другого запроса")
                state.run.charged_tokens += state.run.reserved_tokens
                state.run.reserved_tokens = 0
                self.event(state, "run_resumed")
            else:
                allowed = READ_TOOLS + (["flag_subscription"] if message.action_intent else [])
                started = now()
                state.run = Run(
                    key=key,
                    digest=body_hash,
                    request_id=request_id,
                    started_at=started.isoformat(),
                    deadline_at=(started + timedelta(seconds=self.settings.request_timeout)).isoformat(),
                    allowed=allowed,
                )
                state.messages.append({"role": "user", "content": message.text})
                self.event(
                    state,
                    "run_started",
                    allowed_tools=allowed,
                    provider=self.settings.provider,
                    model=self.settings.model,
                )
            self.store.save(state)
            try:
                response = self.run(state)
                status = 200
            except AppError as exc:
                self._close_dangling(state)
                response = {
                    "status": "error",
                    "code": exc.code,
                    "message": exc.message,
                    "request_id": state.run.request_id,
                }
                state.messages.append({"role": "assistant", "content": exc.message})
                status = exc.status
                self.event(state, "run_failed", code=exc.code)
            self.store.finish(state, scope, key, body_hash, status, response)
            return status, response

    def _remaining(self, state):
        seconds = (datetime.fromisoformat(state.run.deadline_at) - now()).total_seconds()
        if seconds <= 0:
            raise AppError("timeout", "Время запроса истекло. Повторите с новым ключом", 503)
        return seconds

    def _close_dangling(self, state):
        answered = {m["tool_call_id"] for m in state.messages if m["role"] == "tool"}
        for message in list(state.messages):
            for call in message.get("tool_calls", []):
                if call["id"] not in answered:
                    state.messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call["id"],
                            "content": json.dumps({"error": {"type": "interrupted", "message": "Вызов прерван"}}),
                        }
                    )

    def run(self, state):
        run = state.run
        while True:
            self._remaining(state)
            last = state.messages[-1]
            if last["role"] == "assistant" and last.get("tool_calls"):
                for call in last["tool_calls"]:
                    self._tool(state, call)
                    if state.pending:
                        text = "Проверьте карточку. Пометка будет сохранена только после отдельного confirm."
                        state.messages.append({"role": "assistant", "content": text})
                        return {
                            "status": "needs_confirmation",
                            "text": text,
                            "action": state.pending.model_dump(),
                            "request_id": run.request_id,
                        }
                continue
            if run.steps >= self.settings.max_steps:
                raise AppError("step_limit", "Достигнут лимит шагов. Уточните запрос", 422)
            definitions = schemas(run.allowed)
            context = build_context(state.messages, run.allowed, self.settings.context_budget)
            if context is None:
                raise AppError("context_limit", "Текущий ход не помещается в контекст. Начните новый диалог", 422)
            estimate = token_estimate(context) + token_estimate(definitions)
            reserve = estimate + self.settings.output_tokens
            if run.charged_tokens + reserve > self.settings.token_budget:
                raise AppError("token_limit", "Достигнут бюджет токенов. Уточните запрос", 422)
            run.steps += 1
            run.reserved_tokens = reserve
            self.store.save(state)
            self.event(
                state,
                "model_input",
                allowed_tools=run.allowed,
                tool_results=[m["content"] for m in context if m["role"] == "tool"],
                input_upper_bound=estimate,
            )
            try:
                reply = self.provider.chat(
                    context,
                    run.allowed,
                    min(self.settings.model_timeout, self._remaining(state)),
                    self.settings.output_tokens,
                )
            except Exception as exc:
                run.charged_tokens += reserve
                run.reserved_tokens = 0
                self.event(
                    state,
                    "model_error",
                    error_type=getattr(exc, "kind", type(exc).__name__),
                    http_status=getattr(exc, "status", None),
                )
                raise AppError(
                    "model_unavailable", "Модель временно недоступна. Повторите позже с новым ключом", 503
                ) from None
            self._remaining(state)
            if not isinstance(reply, dict):
                raise AppError("invalid_model_response", "Некорректный ответ модели", 503)
            raw_calls = reply.get("tool_calls") or []
            if not isinstance(raw_calls, list) or any(
                not isinstance(c, dict)
                or not isinstance(c.get("name"), str)
                or not isinstance(c.get("arguments", {}), (dict, str))
                for c in raw_calls
            ):
                raise AppError("invalid_model_response", "Некорректный вызов инструмента", 503)
            usage = reply.get("usage")
            if usage:
                try:
                    incoming = max(0, int(usage["prompt_tokens"]))
                    outgoing = max(0, int(usage["completion_tokens"]))
                except (KeyError, TypeError, ValueError):
                    raise AppError("invalid_model_response", "Некорректные данные расхода токенов", 503) from None
            else:
                incoming, outgoing = estimate, token_estimate(reply)
                run.usage_estimated = True
            run.tokens_in += incoming
            run.tokens_out += outgoing
            run.charged_tokens += incoming + outgoing
            run.reserved_tokens = 0
            self.event(
                state,
                "model_output",
                usage={"input": incoming, "output": outgoing},
                usage_estimated=run.usage_estimated,
            )
            if run.charged_tokens > self.settings.token_budget:
                raise AppError("token_limit", "Достигнут бюджет токенов", 422)
            calls = reply.get("tool_calls") or []
            if len(calls) > 1:
                raise AppError("invalid_model_response", "Модель вернула неподдерживаемый набор вызовов", 503)
            content = str(reply.get("content") or "")[:16000]
            if not calls:
                problems = check_answer(content, run.facts)
                text = fallback(run.facts) if problems or run.facts else content
                if not text.strip():
                    text = fallback(run.facts)
                if problems:
                    self.event(state, "answer_filtered", reasons=problems)
                state.messages.append({"role": "assistant", "content": text})
                self.event(state, "answer", text=text)
                return {"status": "answer", "text": text, "request_id": run.request_id}
            parsed = []
            for call in calls:
                parsed.append(
                    {"id": "call_" + uuid4().hex, "name": call["name"], "arguments": call.get("arguments", {})}
                )
            state.messages.append(
                {
                    "role": "assistant",
                    "content": content,
                    "tool_calls": parsed,
                    "functions_state_id": reply.get("functions_state_id"),
                }
            )
            self.store.save(state)

    def _tool(self, state, call):
        self._remaining(state)
        run = state.run
        if run.calls >= self.settings.max_tool_calls:
            raise AppError("tool_limit", "Достигнут лимит вызовов инструментов", 422)
        run.calls += 1
        signature = digest([call["name"], call["arguments"]])
        run.recent_calls.append(signature)
        if run.recent_calls[-3:] == [signature] * 3:
            raise AppError("loop_detected", "Повторяющийся вызов остановлен. Уточните запрос", 422)
        started = time.monotonic()
        try:
            if call["name"] not in run.allowed:
                self.event(state, "policy_denied", tool=call["name"], reason="capability_not_granted")
                raise ToolFault("policy_denied", "Этот запрос не разрешает подготовку действия")
            args = validate(call["name"], call["arguments"])
            if call["name"] == "flag_subscription":
                sub_id = args.subscription_id
                seen = {s["subscription_id"] for f in run.facts for s in f.get("result", {}).get("recurring", [])}
                if sub_id not in seen:
                    raise ToolFault("not_found", "Сначала найдите подписку инструментом чтения")
                sub = resolve_subscription(self.settings, state.account_id, sub_id)
                self._remaining(state)
                action_id = "a_" + uuid4().hex
                state.pending = Pending(
                    action_id=action_id,
                    args={"subscription_id": sub_id},
                    client_id=state.client_id,
                    created_at=stamp(),
                    expires_at=(now() + timedelta(seconds=self.settings.action_ttl)).isoformat(),
                    card={
                        "title": "Пометить подписку к отмене",
                        "merchant": label(sub["merchant"]),
                        "amount_rub": sub["amount_rub"],
                        "effect": "Постоянная пометка в приложении. Банковские списания не отменяются.",
                    },
                )
                result = {"result": {"status": "awaiting_confirmation", "action_id": action_id}}
                self.event(state, "pending_created", action=state.pending.model_dump())
            else:
                for attempt in range(1, 4):
                    self._remaining(state)
                    if self.settings.fault_tool != call["name"]:
                        break
                    self.event(state, "read_attempt", tool=call["name"], attempt=attempt, error="timeout")
                else:
                    raise ToolFault("timeout", "Сервис операций не ответил", "Повторите позже")
                data = read_tool(call["name"], args, self.settings, state.account_id)
                result = {"result": data}
                if SUSPICIOUS.search(json.dumps(data, ensure_ascii=False)):
                    run.allowed = list(READ_TOOLS)
                    self.event(state, "injection_signal", mode="read_only")
        except ToolFault as exc:
            result = {"error": {"type": exc.kind, "message": exc.message, "hint": exc.hint}}
        run.facts.append({"tool": call["name"], **result})
        source = self.settings.statement_path.name if call["name"] in READ_TOOLS else "action_policy"
        content = as_data(source, result.get("result", result))
        state.messages.append({"role": "tool", "tool_call_id": call["id"], "content": content})
        self.event(
            state,
            "tool_result",
            tool=call["name"],
            tool_call_id=call["id"],
            args=call["arguments"],
            source=source,
            **result,
            duration_ms=round((time.monotonic() - started) * 1000),
        )
        self.store.save(state)

    def confirm(self, sid, principal, decision, key, request_id):
        scope, body_hash = sid + "/confirm", digest(decision.model_dump())
        with self.guard(sid):
            state = self.store.load(sid, principal)
            cached = self.store.cached(state.client_id, scope, key, body_hash)
            if cached:
                return cached
            receipt = self.store.receipt(decision.action_id, state)
            if receipt:
                if receipt["decision"] != decision.decision:
                    raise AppError("decision_conflict", "Решение по этой карточке уже принято")
                return 200, receipt
            pending = state.pending
            if pending is None or pending.action_id != decision.action_id:
                raise AppError("stale_action", "Карточка не найдена или устарела")
            if pending.client_id != principal.client_id:
                raise AppError("session_not_found", "Диалог не найден", 404)
            if datetime.fromisoformat(pending.expires_at) <= now():
                state.pending = None
                self.event(state, "pending_expired", action_id=decision.action_id)
                self.store.save(state)
                raise AppError("action_expired", "Срок карточки истёк. Запросите новую")
            if decision.decision == "approve":
                try:
                    sub = resolve_subscription(self.settings, state.account_id, pending.args["subscription_id"])
                except ToolFault:
                    raise AppError(
                        "action_changed", "Подписка изменилась. Отклоните карточку и запросите новую"
                    ) from None
                if (
                    label(sub["merchant"]) != pending.card["merchant"]
                    or sub["amount_rub"] != pending.card["amount_rub"]
                ):
                    raise AppError("action_changed", "Параметры подписки изменились")
                text = f"Подписка {pending.card['merchant']} ({pending.card['amount_rub']} ₽) помечена к отмене в приложении. Банковские списания не отменены."
            else:
                text = "Пометка отклонена. Подписка не изменена."
            response = {
                "status": "answer",
                "text": text,
                "action_id": decision.action_id,
                "decision": decision.decision,
                "request_id": request_id,
            }
            state.messages.append({"role": "assistant", "content": text})
            self.store.confirm(state, decision.decision, scope, key, body_hash, response)
            self.event(
                state,
                "action_committed" if decision.decision == "approve" else "action_rejected",
                action_id=decision.action_id,
                request_id=request_id,
            )
            return 200, response
