"""The agents in AgentCore Runtime, checked without AWS: the Runtime server's contract, its retries, and the
agent Lambda handing only the agents' jobs to it (a fake AgentCore client stands in for InvokeAgentRuntime).

  * /ping says HealthyBusy while a job runs and Healthy when none does: that is what keeps a session alive.
  * /invocations answers "accepted" at once and runs the job in the background; it takes only agent jobs.
  * A temporary error in Runtime sends the job to its queue again, one attempt further on.
  * The agent Lambda hands investigate_pack / resolve_pack to Runtime with a session id of 33+ characters, runs
    group_batch itself, and reports the record when Runtime does not accept (so SQS tries again).
"""

from __future__ import annotations

import io
import json
import threading

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def runtime(monkeypatch):
    """The Runtime server, with the job itself replaced by one a test controls."""
    from app.workers import runner, runtime_server

    gate, ran = threading.Event(), []

    def job(body, receive_count=1):
        ran.append(body)
        gate.wait(5)

    monkeypatch.setattr(runner, "handle", job)
    yield TestClient(runtime_server.create_app()), gate, ran
    gate.set()


def _wait_until(predicate, seconds: float = 5.0) -> None:
    import time

    end = time.monotonic() + seconds
    while not predicate():
        if time.monotonic() > end:
            raise AssertionError("timed out")
        time.sleep(0.02)


def test_ping_is_busy_exactly_while_a_job_runs(runtime):
    client, gate, ran = runtime
    first = client.get("/ping").json()
    assert first["status"] == "Healthy" and isinstance(first["time_of_last_update"], int)
    r = client.post("/invocations", json={"task": "investigate_pack", "arg": 7, "priority": "normal", "attempt": 1})
    assert r.status_code == 200 and r.json() == {"status": "accepted", "task": "investigate_pack", "arg": 7}
    _wait_until(lambda: ran)
    assert client.get("/ping").json()["status"] == "HealthyBusy"
    gate.set()
    _wait_until(lambda: client.get("/ping").json()["status"] == "Healthy")


def test_only_agent_jobs_are_taken(runtime):
    client, _, ran = runtime
    assert client.post("/invocations", json={"task": "read_file", "arg": 1}).status_code == 422
    assert client.post("/invocations", json=["not", "a", "job"]).status_code == 422
    assert ran == []


def test_a_temporary_error_sends_the_job_again(queue, monkeypatch):
    from app.services.pipeline import TemporaryError
    from app.workers import runner, runtime_server

    def busy(body, receive_count=1):
        raise TemporaryError("429 too many requests")

    monkeypatch.setattr(runner, "handle", busy)
    before = len(queue.pending)
    runtime_server._busy(+1)
    runtime_server.run({"task": "resolve_pack", "arg": 12, "priority": "urgent", "attempt": 2, "headers": {}})
    try:
        [again] = queue.pending[before:]
        assert (again.task, again.arg, again.queue, again.body["attempt"]) == ("resolve_pack", 12, "agent.urgent", 3)
    finally:
        queue.pending = queue.pending[:before]


class FakeAgentCore:
    """Records InvokeAgentRuntime calls; answers like Runtime does."""

    def __init__(self, answer: dict | None = None):
        self.calls: list[dict] = []
        self.answer = {"status": "accepted"} if answer is None else answer

    def invoke_agent_runtime(self, **kw):
        self.calls.append(kw)
        return {"statusCode": 200, "contentType": "application/json",
                "response": io.BytesIO(json.dumps(self.answer).encode())}


def _record(body: dict, count: int = 1) -> dict:
    return {"messageId": "m-1", "receiptHandle": "r-1", "body": json.dumps(body),
            "attributes": {"ApproximateReceiveCount": str(count)},
            "eventSourceARN": "arn:aws:sqs:ap-south-1:123456789012:crossexam-agent-normal"}


@pytest.fixture
def with_runtime(monkeypatch):
    from app.config import settings
    from app.workers import agentcore

    fake = FakeAgentCore()
    monkeypatch.setattr(settings, "agent_runtime_arn",
                        "arn:aws:bedrock-agentcore:ap-south-1:123456789012:runtime/crossexam_agents-abc123")
    monkeypatch.setattr(agentcore, "_agentcore", lambda: fake)
    return fake


def test_the_agent_lambda_hands_agent_jobs_to_runtime(with_runtime, monkeypatch):
    from app.workers import jobs
    from app.workers.lambdas import sqs_handler

    ran = []
    monkeypatch.setitem(jobs.JOBS, "investigate_pack", lambda arg, last_try=False: ran.append(arg))
    body = {"task": "investigate_pack", "arg": 42, "priority": "normal", "attempt": 1, "headers": {}}
    assert sqs_handler({"Records": [_record(body, count=2)]}) == {"batchItemFailures": []}
    [call] = with_runtime.calls
    assert ran == [], "the agents did not run in the Lambda"
    assert len(call["runtimeSessionId"]) >= 33 and call["runtimeSessionId"].endswith("-0000000042-try2")
    assert json.loads(call["payload"]) == {**body, "attempt": 2}  # SQS's second delivery: the second try
    assert call["contentType"] == "application/json"


def test_grouping_still_runs_in_the_lambda(with_runtime, monkeypatch):
    from app.workers import jobs
    from app.workers.lambdas import sqs_handler

    ran = []
    monkeypatch.setitem(jobs.JOBS, "group_batch", lambda arg, last_try=False: ran.append(arg))
    body = {"task": "group_batch", "arg": 5, "priority": "normal", "headers": {}}
    assert sqs_handler({"Records": [_record(body)]}) == {"batchItemFailures": []}
    assert ran == [5] and with_runtime.calls == []


def test_a_refusal_from_runtime_is_reported(with_runtime):
    from app.workers.lambdas import sqs_handler

    with_runtime.answer = {"status": "busy"}
    body = {"task": "resolve_pack", "arg": 9, "priority": "bulk", "headers": {}}
    assert sqs_handler({"Records": [_record(body)]}) == {"batchItemFailures": [{"itemIdentifier": "m-1"}]}


def test_session_ids_follow_agentcores_rule():
    from app.workers.agentcore import session_id

    sid = session_id("resolve_pack", 1, 1)
    assert len(sid) >= 33 and sid == session_id("resolve_pack", 1, 1) and sid != session_id("resolve_pack", 1, 2)
