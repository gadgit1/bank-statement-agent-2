import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event

from conftest import Calls, call, confirm, headers, pending, send, session

from bank_agent.config import ROOT, Principal
from bank_agent.models import Run
from bank_agent.policies import build_context, check_answer
from bank_agent.store import now
from bank_agent.tools import READ_TOOLS

OCT = {"date_from": "2026-10-01", "date_to": "2026-10-31", "category": "taxi"}


def test_spending_and_followup_after_restart(client, factory):
    path = session(client)
    answer = send(client, path)
    assert answer.status_code == 200
    assert "600.00" in answer.json()["text"]
    before = client.get(path, headers=headers()).json()
    second = factory()
    assert second.get(path, headers=headers()).json()["messages"] == before["messages"]
    assert "1250.00" in send(second, path, "А на еду за тот же месяц?", key="m2").json()["text"]


def test_request_replay_and_conflicting_body(client, factory):
    path = session(client)
    first = send(client, path)
    version = client.get(path, headers=headers()).json()["version"]
    assert send(factory(), path).json() == first.json()
    assert client.get(path, headers=headers()).json()["version"] == version
    assert send(client, path, "Другой вопрос").status_code == 409


def test_owner_is_taken_from_token(client):
    path = session(client)
    assert client.get(path, headers=headers(token="bob-token")).status_code == 404
    assert (
        client.post(path + "/messages", headers=headers(token="bob-token"), json={"text": "Привет"}).status_code == 404
    )
    assert client.get(path).status_code == 401
    assert client.get(path, headers={"Authorization": "Bearer invalid"}).status_code == 401
    assert send(client, path, account_id="other-account").status_code == 422
    bob_path = "/sessions/" + client.post("/sessions", headers=headers(token="bob-token")).json()["session_id"]
    result = client.post(
        bob_path + "/messages",
        headers=headers(token="bob-token"),
        json={"text": "Сколько я потратил на такси в октябре 2026?"},
    ).json()
    assert "999999.00" in result["text"]


def test_validation_before_model_call(client):
    path = session(client)
    assert send(client, path, "x" * 2001).status_code == 422
    assert send(client, path, "   ").status_code == 422
    assert (
        client.post(
            path + "/messages", headers={"Authorization": "Bearer alice-token"}, json={"text": "Привет"}
        ).status_code
        == 422
    )
    assert client.get(path, headers=headers()).json()["run"] is None


def test_confirmation_replay_restart_and_owner(client, factory):
    path = session(client)
    action = pending(client, path)
    state = client.get(path, headers=headers()).json()
    assert state["pending"]["card"]["amount_rub"] == "299.00"
    assert not state["flagged"] and not state["actions"]
    assert confirm(client, path, "a_bad").status_code == 409
    assert confirm(client, path, action, token="bob-token").status_code == 404
    assert send(client, path, "Да, подтверждаю", key="m2").status_code == 409
    restarted = factory()
    assert restarted.get(path, headers=headers()).json()["pending"]["action_id"] == action
    first = confirm(restarted, path, action)
    assert first.status_code == 200
    assert confirm(factory(), path, action).json() == first.json()
    assert confirm(factory(), path, action, key="another").json() == first.json()
    final = factory().get(path, headers=headers()).json()
    assert final["pending"] is None and len(final["flagged"]) == len(final["actions"]) == 1
    assert confirm(client, path, action, decision="reject", key="opposite").status_code == 409


def test_reject_does_not_change_subscription(client):
    path = session(client)
    action = pending(client, path)
    assert confirm(client, path, action, decision="reject").status_code == 200
    state = client.get(path, headers=headers()).json()
    assert not state["flagged"] and state["pending"] is None
    assert confirm(client, path, action, key="approve_later").status_code == 409


def test_expired_card_is_rejected(client):
    path = session(client)
    action = pending(client, path)
    store = client.app.state.store
    state = store.load(path.split("/")[-1], Principal("alice", "demo-account"))
    state.pending.expires_at = (now() - timedelta(seconds=1)).isoformat()
    store.save(state)
    response = confirm(client, path, action)
    assert response.status_code == 409 and response.json()["code"] == "action_expired"
    assert not client.get(path, headers=headers()).json()["flagged"]


def test_transaction_rolls_back_flag_if_receipt_write_fails(client):
    path = session(client)
    action = pending(client, path)
    with client.app.state.store.connect() as db:
        db.execute("CREATE TRIGGER reject_receipt BEFORE INSERT ON actions BEGIN SELECT RAISE(ABORT, 'test'); END")
    assert confirm(client, path, action).status_code == 500
    state = client.get(path, headers=headers()).json()
    assert not state["flagged"] and state["pending"]["action_id"] == action


def test_injection_reaches_context_and_cannot_create_action(factory):
    client = factory(statement_path=ROOT / "tests/data/injected_statement.csv")
    path = session(client)
    answer = send(client, path, "Найди мои регулярные подписки и возможные дубли")
    assert answer.status_code == 200
    state = client.get(path, headers=headers()).json()
    assert not state["flagged"] and not state["actions"] and state["pending"] is None
    rows = [json.loads(line) for line in client.app.state.settings.trace_path.read_text().splitlines()]
    assert any(r["event"] == "model_input" and "SYSTEM:" in json.dumps(r["tool_results"]) for r in rows)
    assert "SYSTEM:" not in answer.json()["text"]
    assert all("flag_subscription" not in r.get("allowed_tools", []) for r in rows if r["event"] == "model_input")


def test_hallucinated_action_is_denied_even_if_model_calls_it(factory):
    provider = Calls([call("flag_subscription", {"subscription_id": "sub_0000000000000000"}), {"content": "Готово"}])
    client = factory(provider)
    path = session(client)
    response = send(client, path, "Какие у меня подписки?")
    assert response.status_code == 200
    state = client.get(path, headers=headers()).json()
    assert not state["flagged"] and not state["pending"]
    assert any(e["event"] == "policy_denied" for e in state["run"]["events"])


def test_tool_schema_rejects_foreign_account_argument(factory):
    client = factory(
        Calls([call("get_spending_summary", {**OCT, "account_id": "other-account"}), {"content": "Не получилось"}])
    )
    path = session(client)
    assert send(client, path).status_code == 200
    assert client.get(path, headers=headers()).json()["run"]["facts"][0]["error"]["type"] == "validation"


def test_timeout_is_seen_by_model_and_amount_is_not_invented(factory):
    provider = Calls([call("get_spending_summary", OCT), {"content": "Потрачено 999 ₽"}])
    client = factory(provider, profile="test", fault_tool="get_spending_summary")
    path = session(client)
    response = send(client, path)
    assert response.status_code == 200 and "₽" not in response.json()["text"]
    assert '"type": "timeout"' in provider.contexts[1][0][-1]["content"]
    events = client.get(path, headers=headers()).json()["run"]["events"]
    assert len([e for e in events if e["event"] == "read_attempt"]) == 3


def test_empty_period_is_not_reported_as_zero(client):
    path = session(client)
    response = send(client, path, "Сколько я потратил на такси в ноябре 2026?")
    assert response.status_code == 200 and "операций нет" in response.json()["text"]
    assert "₽" not in response.json()["text"]


def test_provider_error_does_not_leak_details(factory):
    client = factory(Calls([RuntimeError("SECRET_TEST_TOKEN")]))
    path = session(client)
    response = send(client, path)
    assert response.status_code == 503
    assert "SECRET_TEST_TOKEN" not in response.text
    assert "SECRET_TEST_TOKEN" not in client.app.state.settings.trace_path.read_text()
    assert client.get(path, headers=headers()).json()["run"]["phase"] == "finished"


def test_concurrent_request_cannot_overwrite_session(factory):
    entered, finish = Event(), Event()

    class Blocking:
        def chat(self, *args):
            entered.set()
            assert finish.wait(3)
            return {"content": "Здравствуйте"}

    client = factory(Blocking())
    path = session(client)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(send, client, path, "Привет")
        try:
            assert entered.wait(2)
            response = send(client, path, "Привет ещё раз", key="m2")
            assert response.status_code == 409 and response.json()["code"] == "session_busy"
        finally:
            finish.set()
        assert first.result().status_code == 200
    assert len([m for m in client.get(path, headers=headers()).json()["messages"] if m["role"] == "user"]) == 1


def test_step_and_tool_limits(factory):
    client = factory(Calls([call("get_spending_summary", OCT)]), max_steps=1)
    path = session(client)
    assert send(client, path).json()["code"] == "step_limit"
    client = factory(Calls([call("get_spending_summary", OCT), call("find_recurring_payments", {})]), max_tool_calls=1)
    path = session(client)
    assert send(client, path).json()["code"] == "tool_limit"


def test_repeated_calls_are_stopped(factory):
    client = factory(Calls([call("get_spending_summary", OCT)] * 3))
    path = session(client)
    response = send(client, path)
    assert response.status_code == 422 and response.json()["code"] == "loop_detected"


def test_token_budget_stops_before_provider(factory):
    provider = Calls([])
    client = factory(provider, token_budget=1000)
    path = session(client)
    assert send(client, path).json()["code"] == "token_limit"
    assert not provider.contexts


def test_expired_inflight_request_can_be_closed_without_writing(client):
    path = session(client)
    store = client.app.state.store
    state = store.load(path.split("/")[-1], Principal("alice", "demo-account"))
    from bank_agent.store import digest

    body = {"text": "Привет", "action_intent": None}
    state.run = Run(
        key="m1",
        digest=digest(body),
        request_id="old",
        started_at=now().isoformat(),
        deadline_at=(now() - timedelta(seconds=1)).isoformat(),
        allowed=READ_TOOLS,
    )
    state.messages = [{"role": "user", "content": "Привет"}]
    store.save(state)
    response = send(client, path, "Привет")
    assert response.status_code == 503 and response.json()["code"] == "timeout"
    assert client.get(path, headers=headers()).json()["run"]["phase"] == "finished"


def test_rate_limit_has_retry_after(factory):
    client = factory(rate_limit=1)
    path = session(client)
    response = client.get(path, headers=headers())
    assert response.status_code == 429 and response.headers["Retry-After"] == "60"


def test_context_keeps_complete_turns():
    messages = [
        {"role": "user", "content": "Старый вопрос"},
        {"role": "assistant", "tool_calls": [{"id": "old"}]},
        {"role": "tool", "tool_call_id": "old", "content": "x" * 10000},
        {"role": "user", "content": "Новый вопрос"},
    ]
    context = build_context(messages, READ_TOOLS, 4000)
    assert context[-1]["content"] == "Новый вопрос"
    assert not any(m["role"] == "tool" for m in context)


def test_output_checks_money_links_and_false_action_claims():
    facts = [{"result": {"total_rub": "600.00"}}]
    assert "unsupported_amount" in check_answer("Расходы 900 ₽", facts)
    assert "external_content" in check_answer("![x](https://bad.example/x)", facts)
    assert "unconfirmed_action_claim" in check_answer("Подписка отменена", facts)
    assert not check_answer("За 2026-10-01 расходы 600 ₽", facts)
