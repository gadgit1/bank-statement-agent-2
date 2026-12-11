import multiprocessing
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest
from gigachat.models import FunctionCall

from bank_agent.llm import GigaChatLLM
from bank_agent.policies import SYSTEM_PROMPT
from bank_agent.tools import READ_TOOLS


def hung_worker(*args):
    time.sleep(60)


def test_model_process_is_stopped_at_deadline(settings, monkeypatch):
    import bank_agent.llm as module

    monkeypatch.setattr(module, "_request_worker", hung_worker)
    before = {p.pid for p in multiprocessing.active_children()}
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        GigaChatLLM(settings).chat([], READ_TOOLS, 0.15, 50)
    assert time.monotonic() - started < 2
    assert {p.pid for p in multiprocessing.active_children()} == before


def test_adapter_serializes_function_history_and_reads_usage(settings, monkeypatch):
    requests = []

    class Client:
        def __init__(self, **kwargs):
            assert kwargs["verify_ssl_certs"] is True
            assert kwargs["ssl_context"].check_hostname
            assert kwargs["max_retries"] == 0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def chat(self, request):
            requests.append(request)
            message = SimpleNamespace(content="600 ₽", function_call=None, functions_state_id="state-1")
            return SimpleNamespace(
                choices=[SimpleNamespace(message=message)], usage=SimpleNamespace(prompt_tokens=25, completion_tokens=5)
            )

    import gigachat

    monkeypatch.setattr(gigachat, "GigaChat", Client)
    settings = replace(settings, credentials="test-credentials")
    history = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": "Сколько такси?"},
        {
            "role": "assistant",
            "content": "",
            "functions_state_id": "state-old",
            "tool_calls": [
                {
                    "id": "call1",
                    "name": "get_spending_summary",
                    "arguments": {"date_from": "2026-10-01", "date_to": "2026-10-31", "category": "taxi"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call1", "content": '{"total_rub":"600.00"}'},
    ]
    result = GigaChatLLM(settings)._chat(history, READ_TOOLS, 2, 100)
    request = requests[0]
    assert request.messages[-1].role == "function"
    assert request.messages[-1].name == "get_spending_summary"
    assert request.messages[-2].functions_state_id == "state-old"
    assert isinstance(request.messages[-2].function_call, FunctionCall)
    assert result["usage"] == {"prompt_tokens": 25, "completion_tokens": 5}
    assert not result["usage_estimated"]
    assert {f.name for f in request.functions} == set(READ_TOOLS)


def test_adapter_preserves_function_call_parameters(settings, monkeypatch):
    class Client:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def chat(self, request):
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content="",
                            functions_state_id="x",
                            function_call=FunctionCall(name="find_recurring_payments", arguments={"min_months": 3}),
                        )
                    )
                ],
                usage=SimpleNamespace(prompt_tokens=15, completion_tokens=10),
            )

    import gigachat

    monkeypatch.setattr(gigachat, "GigaChat", Client)
    result = GigaChatLLM(replace(settings, credentials="test"))._chat(
        [{"role": "user", "content": "Подписки"}], READ_TOOLS, 2, 50
    )
    assert result["tool_calls"] == [{"name": "find_recurring_payments", "arguments": {"min_months": 3}}]
