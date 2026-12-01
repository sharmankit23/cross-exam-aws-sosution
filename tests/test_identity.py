"""The agents' model key from AgentCore Identity, checked without AWS (a fake Identity client).

  * Runtime's own workload token (the WorkloadAccessToken header) is used when it arrives.
  * Without it, the process asks for a token for the stack's workload identity.
  * The key is fetched once per process, and never shows in a log line.
  * No key, no job: /invocations answers 503 and nothing runs (the agent Lambda reports the record, SQS retries).
  * Off unless a credential provider is named (the Lambdas and the tests keep their key from SSM or .env).
"""

from __future__ import annotations

import io
import json
import sys

import pytest
from fastapi.testclient import TestClient

KEY = "sk-or-v1-0123456789abcdef"


class FakeIdentity:
    def __init__(self, key: str = KEY, fail: bool = False):
        self.key, self.fail, self.calls = key, fail, []

    def get_workload_access_token(self, workloadName):
        self.calls.append(("token", workloadName))
        return {"workloadAccessToken": f"wat-for-{workloadName}"}

    def get_resource_api_key(self, workloadIdentityToken, resourceCredentialProviderName):
        self.calls.append(("key", workloadIdentityToken, resourceCredentialProviderName))
        if self.fail:
            raise RuntimeError("AccessDeniedException")
        return {"apiKey": self.key}


@pytest.fixture
def identity(monkeypatch):
    from app.config import settings
    from app.workers import identity

    fake = FakeIdentity()
    monkeypatch.setattr(identity, "_client", fake)
    monkeypatch.setattr(settings, "llm_provider", "openrouter")
    monkeypatch.setattr(settings, "openrouter_api_key", "")
    monkeypatch.setattr(settings, "openrouter_key_provider", "crossexam-openrouter")
    monkeypatch.setattr(settings, "agent_workload_identity", "crossexam-agents")
    return fake


@pytest.fixture
def runtime(monkeypatch, identity):
    from app.workers import runner, runtime_server

    ran = []
    monkeypatch.setattr(runner, "handle", lambda body, receive_count=1: ran.append(body))
    return TestClient(runtime_server.create_app()), ran


JOB = {"task": "investigate_pack", "arg": 7, "priority": "normal", "attempt": 1}


def test_runtimes_own_token_is_used_when_it_arrives(runtime, identity):
    from app.config import settings

    client, _ = runtime
    r = client.post("/invocations", json=JOB, headers={"WorkloadAccessToken": "wat-from-runtime"})
    assert r.status_code == 200
    assert identity.calls == [("key", "wat-from-runtime", "crossexam-openrouter")]
    assert settings.openrouter_api_key == KEY


def test_without_the_header_the_process_asks_for_its_own_token(runtime, identity):
    client, _ = runtime
    assert client.post("/invocations", json=JOB).status_code == 200
    assert identity.calls == [("token", "crossexam-agents"),
                              ("key", "wat-for-crossexam-agents", "crossexam-openrouter")]


def test_the_key_is_fetched_once_per_process(runtime, identity):
    client, ran = runtime
    for _ in range(3):
        assert client.post("/invocations", json=JOB, headers={"WorkloadAccessToken": "t"}).status_code == 200
    assert len([c for c in identity.calls if c[0] == "key"]) == 1


def test_no_key_no_job(runtime, identity):
    from app.workers import runtime_server

    client, ran = runtime
    identity.fail = True
    r = client.post("/invocations", json=JOB, headers={"WorkloadAccessToken": "t"})
    assert r.status_code == 503
    assert ran == [] and client.get("/ping").json()["status"] == "Healthy"
    assert runtime_server._running == 0


def test_the_key_and_token_never_show_in_a_log_line(identity):
    from app.observability import logging as obs
    from app.workers import identity as module

    out = io.StringIO()
    obs.configure(stream=out)
    try:
        module.load_model_key({"WorkloadAccessToken": "wat-secret-token"})
        obs.get_logger("t").info("calling the model", auth=f"Bearer {KEY}")
    finally:
        obs.configure(stream=sys.stdout)
    text = out.getvalue()
    assert "model key from AgentCore Identity" in text
    assert KEY not in text and "wat-secret-token" not in text
    line = json.loads(text.splitlines()[0])
    assert line["token_from"] == "runtime" and line["provider"] == "crossexam-openrouter"


def test_off_unless_a_provider_is_named(identity, monkeypatch):
    from app.config import settings
    from app.workers import identity as module

    monkeypatch.setattr(settings, "openrouter_key_provider", "")
    module.load_model_key({"WorkloadAccessToken": "t"})
    monkeypatch.setattr(settings, "openrouter_key_provider", "crossexam-openrouter")
    monkeypatch.setattr(settings, "llm_provider", "fake")
    module.load_model_key({"WorkloadAccessToken": "t"})
    assert identity.calls == [] and settings.openrouter_api_key == ""
