"""SQS and DynamoDB, checked without the cloud (moto: a fake SQS and DynamoDB in this process).

  * An SQS message carries the work, its priority, and the headers that lead back to the request and trace.
  * A batch goes the whole way over SQS: upload, read_file, then group_batch on the agent queue. Each message
    is taken the way the Lambda takes it: receive it, runner.handle(), delete it.
  * The rate limiter's DynamoDB bucket: a burst, then a wait; never a token spent twice, even when takers
    race; and calls go ahead (with a warning) if the table cannot be reached.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from tests.conftest import as_user


def _messages(sqs, url) -> list[dict]:
    got = sqs.receive_message(QueueUrl=url, MaxNumberOfMessages=10, AttributeNames=["ApproximateReceiveCount"])
    out = []
    for m in got.get("Messages", []):
        sqs.delete_message(QueueUrl=url, ReceiptHandle=m["ReceiptHandle"])
        out.append((json.loads(m["Body"]), int(m["Attributes"]["ApproximateReceiveCount"])))
    return out


def test_a_message_carries_the_work_and_its_headers(fake_aws):
    from app.observability import logging as obs
    from app.workers import queue

    sqs, urls = fake_aws
    obs.bind(request_id="req-1")
    try:
        queue.send("read_file", 7, "urgent")
        queue.send("resolve_pack", 3, "bulk")
    finally:
        obs.clear()
    q = queue.backend()
    assert q.waiting("reader", "urgent") == 1 and q.waiting("agent", "bulk") == 1 and q.waiting("reader", "normal") == 0
    assert q.numbers()["reader.urgent"] == {"waiting": 1, "oldest_s": None}  # SQS: the age is CloudWatch's
    q.ping()
    [(m, count)] = _messages(sqs, urls[("reader", "urgent")])
    assert (m["task"], m["arg"], m["priority"], count) == ("read_file", 7, "urgent", 1)
    assert m["headers"]["request_id"] == "req-1" and m["headers"]["sent_at"] > 0
    assert _messages(sqs, urls[("agent", "bulk")])[0][0]["task"] == "resolve_pack"


def _new_eway_bill() -> bytes:
    """A demo e-way bill with new numbers: read by code (no model), and new to the system."""
    e = json.loads(Path("demo-data/files/0001_ewaybill.json").read_text(encoding="utf-8"))
    e.update(ewbNo=899999900001, docNo="TI99901")
    e["VehiclListDetails"] = [{"vehicleNo": "KA01ZZ9001"}]
    return json.dumps(e, indent=2).encode()


def test_a_batch_goes_the_whole_way_over_sqs(api, fake_aws, queue):
    """Upload, read, group: every step's message on SQS, none in the memory queue."""
    from app.workers.runner import handle

    sqs, urls = fake_aws
    before = len(queue.pending)
    r = api.post("/batches", files=[("files", ("sqs_ewaybill.json", _new_eway_bill(), "application/json"))],
                 data={"name": "over SQS", "priority": "urgent"}, headers=as_user("meera"))
    assert r.status_code == 202, r.text
    batch_id = r.json()["id"]

    ran = []
    for _ in range(10):  # what the Lambdas do: take a message, run it, delete it
        got = [(pool, p, m, n) for (pool, p), url in urls.items() for m, n in _messages(sqs, url)]
        if not got:
            break
        for pool, p, m, n in got:
            handle(m, receive_count=n)
            ran.append((m["task"], f"{pool}.{p}"))
    assert ran == [("read_file", "reader.urgent"), ("group_batch", "agent.urgent")]
    assert len(queue.pending) == before
    b = api.get(f"/batches/{batch_id}").json()
    assert b["status"] == "done" and b["counts"]["read"] == 1 and sum(b["counts"].values()) == 1
    assert api.get("/readyz").json()["queue"] == "ok"


def test_the_last_try_is_after_the_allowed_retries():
    from app.config import settings
    from app.workers.runner import is_last_try

    assert not is_last_try(1) and not is_last_try(settings.task_max_retries)
    assert is_last_try(settings.task_max_retries + 1)


def test_the_dynamodb_bucket_allows_a_burst_then_waits(fake_aws):
    from app.agents import ratelimit

    rate, capacity = 60 / 60000.0, 6  # 60 calls a minute: a burst of 6, then one a second
    waits = [ratelimit._take("ratelimit:t1", rate, capacity) for _ in range(7)]
    assert waits[:6] == [0] * 6 and 0 < waits[6] <= 1000


def test_racing_takers_never_spend_the_same_token(fake_aws):
    """Twelve takers at once, five tokens: exactly five get one. The conditional write refuses the rest."""
    from app.agents import ratelimit

    tiny = 1 / 3_600_000  # practically no refill during the test
    results, start = [], threading.Barrier(12)

    def taker():
        start.wait()
        results.append(ratelimit._take("ratelimit:race", tiny, 5))

    threads = [threading.Thread(target=taker) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results)[:5] == [0] * 5 and all(w > 0 for w in sorted(results)[5:])


def test_without_its_table_the_limiter_lets_calls_through(fake_aws, monkeypatch, caplog):
    import inspect

    from app.agents import ratelimit
    from app.config import settings

    monkeypatch.setattr(settings, "ratelimit_table", "no-such-table")
    ratelimit.reset()
    acquire = inspect.unwrap(ratelimit.acquire)  # the real limiter (the tests' setup switches it off)
    assert acquire(bucket="gone", rpm=1) < 1  # not limited, not waiting
    assert "rate limiter unavailable" in caplog.text


def test_sqs_needs_its_queue_addresses():
    from app.config import Settings

    with pytest.raises(ValueError, match="SQS_QUEUE_URL_TEMPLATE"):
        Settings(storage_backend="local", sqs_queue_url_template="https://sqs.example/crossexam-reader-normal")


def test_an_agent_has_model_calls_left_after_its_tool_calls():
    """The tool-call limit stops a confused agent; the model-call limit must leave room for every tool call, the
    answer and a retry (a thorough run once stopped at 10 model calls with 2 of its 12 tool calls left)."""
    from app.config import Settings

    s = Settings(storage_backend="local")
    assert s.investigation_model_call_limit >= s.investigation_tool_call_limit + 2
    with pytest.raises(ValueError, match="INVESTIGATION_MODEL_CALL_LIMIT"):
        Settings(storage_backend="local", investigation_model_call_limit=10, investigation_tool_call_limit=12)
