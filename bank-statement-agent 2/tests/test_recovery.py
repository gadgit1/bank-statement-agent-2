import pytest
from conftest import Calls, call, headers, pending, send, session

from bank_agent.config import Principal
from bank_agent.llm import StubLLM
from bank_agent.models import AppError, Message


class SimulatedCrash(BaseException):
    pass


def test_resume_checkpoint_without_duplicate_read_or_user(factory):
    args = {"date_from": "2026-10-01", "date_to": "2026-10-31", "category": "taxi"}
    client = factory(Calls([call("get_spending_summary", args), SimulatedCrash()]))
    path = session(client)
    engine = client.app.state.engine
    principal = Principal("alice", "demo-account")
    message = Message(text="Сколько я потратил на такси в октябре 2026?")
    with pytest.raises(SimulatedCrash):
        engine.message(path.split("/")[-1], principal, message, "resume-key", "original-request")
    restarted = factory(StubLLM())
    response = restarted.post(path + "/messages", headers=headers("resume-key"), json=message.model_dump())
    assert response.status_code == 200 and "600.00" in response.json()["text"]
    state = restarted.get(path, headers=headers()).json()
    assert len([m for m in state["messages"] if m["role"] == "user"]) == 1
    assert len([e for e in state["run"]["events"] if e["event"] == "tool_result"]) == 1
    assert response.json()["request_id"] == "original-request"


def test_resume_card_if_process_dies_before_http_result_is_cached(factory, monkeypatch):
    client = factory()
    path = session(client)
    store = client.app.state.store

    def crash(*args, **kwargs):
        raise SimulatedCrash()

    monkeypatch.setattr(store, "finish", crash)
    engine = client.app.state.engine
    message = Message(text="Найди Video Service и пометь подписку к отмене", action_intent="flag_subscription")
    with pytest.raises(SimulatedCrash):
        engine.message(path.split("/")[-1], Principal("alice", "demo-account"), message, "prepare", "r_original")
    restarted = factory()
    result = restarted.post(path + "/messages", headers=headers("prepare"), json=message.model_dump())
    assert result.status_code == 200 and result.json()["status"] == "needs_confirmation"
    assert (
        restarted.post(path + "/messages", headers=headers("prepare"), json=message.model_dump()).json()
        == result.json()
    )


def test_old_state_version_cannot_overwrite_saved_state(client):
    path = session(client)
    store = client.app.state.store
    principal = Principal("alice", "demo-account")
    a = store.load(path.split("/")[-1], principal)
    b = store.load(a.session_id, principal)
    a.messages.append({"role": "user", "content": "Сохранено"})
    store.save(a)
    b.messages.append({"role": "user", "content": "Устарело"})
    with pytest.raises(AppError, match="state_conflict"):
        store.save(b)
    assert store.load(a.session_id, principal).messages[-1]["content"] == "Сохранено"


def test_pending_cannot_be_replaced_by_another_message(client):
    path = session(client)
    action = pending(client, path)
    assert (
        send(client, path, "Пометь другую подписку", key="new-intent", action_intent="flag_subscription").status_code
        == 409
    )
    assert client.get(path, headers=headers()).json()["pending"]["action_id"] == action
