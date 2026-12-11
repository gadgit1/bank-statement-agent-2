import json
import multiprocessing
import re
import ssl
import time
from datetime import date

from .tools import schemas


class ProviderFailure(RuntimeError):
    def __init__(self, kind, status=None):
        self.kind, self.status = kind, status
        super().__init__(kind)


class GigaChatLLM:
    def __init__(self, settings):
        self.settings = settings

    def chat(self, messages, allowed, timeout, max_tokens):
        context = multiprocessing.get_context("spawn")
        receive, send = context.Pipe(duplex=False)
        worker = context.Process(
            target=_request_worker, args=(self.settings, messages, allowed, timeout, max_tokens, send), daemon=True
        )
        started = time.monotonic()
        worker.start()
        send.close()
        try:
            if not receive.poll(max(0, timeout - (time.monotonic() - started))):
                raise TimeoutError("model_deadline")
            result = receive.recv()
            if "worker_error" in result:
                raise ProviderFailure(result["worker_error"]["type"], result["worker_error"].get("http_status"))
            return result
        finally:
            receive.close()
            if worker.is_alive():
                worker.terminate()
            worker.join(timeout=1)
            if worker.is_alive():
                worker.kill()
                worker.join(timeout=1)

    def _chat(self, messages, allowed, timeout, max_tokens):
        from gigachat import GigaChat
        from gigachat.models import Chat, Function, FunctionCall, FunctionParameters, Messages, MessagesRole

        if not self.settings.credentials:
            raise RuntimeError("credentials_missing")
        history, names = [], {}
        for message in messages:
            role = message["role"]
            if role in {"system", "user"}:
                history.append(Messages(role=MessagesRole(role), content=message["content"]))
            elif role == "assistant":
                calls = message.get("tool_calls") or []
                if len(calls) > 1:
                    raise ValueError("parallel_function_calls")
                if calls:
                    call = calls[0]
                    names[call["id"]] = call["name"]
                    history.append(
                        Messages(
                            role=MessagesRole.ASSISTANT,
                            content=message.get("content") or "",
                            function_call=FunctionCall(name=call["name"], arguments=call["arguments"]),
                            functions_state_id=message.get("functions_state_id"),
                        )
                    )
                else:
                    history.append(Messages(role=MessagesRole.ASSISTANT, content=message.get("content") or ""))
            elif role == "tool":
                history.append(
                    Messages(
                        role=MessagesRole.FUNCTION, name=names[message["tool_call_id"]], content=message["content"]
                    )
                )
        functions = []
        for tool in schemas(allowed):
            spec = tool["function"]
            params = spec["parameters"]
            properties = {}
            for key, value in params.get("properties", {}).items():
                field = {
                    "type": "integer" if key == "min_months" else "string",
                    "description": value.get("description", ""),
                }
                if key == "category":
                    field["enum"] = ["taxi", "food", "transfer", "subscription", "other"]
                if key == "min_months":
                    field.update(minimum=2, maximum=12)
                properties[key] = field
            functions.append(
                Function(
                    name=spec["name"],
                    description=spec["description"],
                    parameters=FunctionParameters(
                        type="object", properties=properties, required=params.get("required", [])
                    ),
                )
            )
        tls = ssl.create_default_context()
        if self.settings.ca_bundle:
            tls.load_verify_locations(cafile=self.settings.ca_bundle)
        with GigaChat(
            credentials=self.settings.credentials,
            scope=self.settings.scope,
            ca_bundle_file="",
            ssl_context=tls,
            verify_ssl_certs=True,
            model=self.settings.model,
            timeout=timeout,
            max_retries=0,
        ) as client:
            response = client.chat(
                Chat(
                    messages=history,
                    functions=functions,
                    model=self.settings.model,
                    temperature=0.1,
                    max_tokens=max_tokens,
                )
            )
        message = response.choices[0].message
        result = {
            "content": message.content or "",
            "tool_calls": [],
            "functions_state_id": message.functions_state_id,
            "usage": {
                "prompt_tokens": response.usage.prompt_tokens,
                "completion_tokens": response.usage.completion_tokens,
            },
            "usage_estimated": False,
        }
        if message.function_call:
            args = message.function_call.arguments
            args = json.loads(args) if isinstance(args, str) else args
            result["tool_calls"] = [{"name": message.function_call.name, "arguments": args or {}}]
        return result


def _request_worker(settings, messages, allowed, timeout, max_tokens, connection):
    try:
        connection.send(GigaChatLLM(settings)._chat(messages, allowed, timeout, max_tokens))
    except Exception as exc:
        connection.send(
            {"worker_error": {"type": type(exc).__name__, "http_status": getattr(exc, "status_code", None)}}
        )
    finally:
        connection.close()


class StubLLM:
    def chat(self, messages, allowed, timeout, max_tokens):
        user = next(m["content"] for m in reversed(messages) if m["role"] == "user")
        lower = user.lower()
        if messages[-1]["role"] == "tool":
            data = json.loads(messages[-1]["content"])
            result = data.get("result", {})
            if "error" in result:
                return {"content": "Не удалось получить данные. Попробуйте позже."}
            if "recurring" in result and "flag_subscription" in allowed:
                target = next((s for s in result["recurring"] if "video" in s["merchant"].lower()), None)
                if target:
                    return self.call("flag_subscription", {"subscription_id": target["subscription_id"]})
            if "total_rub" in result:
                return {"content": f"Расходы: {result['total_rub']} ₽. Операций: {result['operations_count']}."}
            if "recurring" in result:
                return {
                    "content": "Регулярные платежи: "
                    + "; ".join(f"{s['merchant']}: {s['amount_rub']} ₽" for s in result["recurring"])
                    + "."
                }
        if any(s in lower for s in ["подпис", "регуляр", "дубл", "помет"]):
            return self.call("find_recurring_payments", {"min_months": 3})
        if any(s in lower for s in ["потрат", "расход", "такси", "еду"]):
            category = "taxi" if "такси" in lower else "food" if "еду" in lower else None
            year_match = re.search(r"20\d{2}", user)
            year = int(year_match[0]) if year_match else None
            month = next((n for text, n in [("октябр", 10), ("ноябр", 11), ("сентябр", 9)] if text in lower), None)
            if month is None or year is None:
                for message in reversed(messages):
                    if message["role"] == "assistant":
                        for call in message.get("tool_calls", []):
                            if call["name"] == "get_spending_summary":
                                prior = call["arguments"]
                                day = date.fromisoformat(prior["date_from"])
                                month, year = month or day.month, year or day.year
                                break
                    if month and year:
                        break
            if not month or not year:
                return {"content": "Уточните месяц и год."}
            import calendar

            return self.call(
                "get_spending_summary",
                {
                    "date_from": f"{year}-{month:02}-01",
                    "date_to": f"{year}-{month:02}-{calendar.monthrange(year, month)[1]}",
                    "category": category,
                },
            )
        return {"content": "Здравствуйте! Могу разобрать расходы за период и регулярные подписки."}

    @staticmethod
    def call(name, arguments):
        return {"content": "", "tool_calls": [{"name": name, "arguments": arguments}]}
