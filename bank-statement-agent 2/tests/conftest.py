import sys
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bank_agent.api import create_app
from bank_agent.config import Principal, Settings


@pytest.fixture
def settings(tmp_path):
    return Settings(
        db_path=tmp_path / "agent.sqlite",
        trace_path=tmp_path / "trace.jsonl",
        tokens={"alice-token": Principal("alice", "demo-account"), "bob-token": Principal("bob", "other-account")},
        provider="stub",
        rate_limit=10000,
    )


@pytest.fixture
def client(settings):
    with TestClient(create_app(settings), raise_server_exceptions=False) as instance:
        yield instance


class Calls:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.contexts = []

    def chat(self, messages, allowed, timeout, max_tokens):
        self.contexts.append((messages, list(allowed)))
        result = next(self.replies)
        if isinstance(result, BaseException):
            raise result
        return result


def call(name, args):
    return {"tool_calls": [{"name": name, "arguments": args}]}


def headers(key="request-1", token="alice-token"):
    return {"Authorization": "Bearer " + token, "Idempotency-Key": key}


def session(client):
    response = client.post("/sessions", headers=headers())
    assert response.status_code == 201
    return "/sessions/" + response.json()["session_id"]


def send(client, path, text="Сколько я потратил на такси в октябре 2026?", key="m1", **fields):
    return client.post(path + "/messages", headers=headers(key), json={"text": text, **fields})


def pending(client, path):
    response = send(client, path, "Найди Video Service и пометь подписку к отмене", action_intent="flag_subscription")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "needs_confirmation"
    return response.json()["action"]["action_id"]


def confirm(client, path, action_id, decision="approve", key="c1", token="alice-token"):
    return client.post(
        path + "/confirm", headers=headers(key, token), json={"action_id": action_id, "decision": decision}
    )


@pytest.fixture
def factory(settings):
    def make(provider=None, **changes):
        return TestClient(create_app(replace(settings, **changes), provider), raise_server_exceptions=False)

    return make
