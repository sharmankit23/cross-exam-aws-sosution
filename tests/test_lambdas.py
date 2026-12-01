"""The Lambda handlers, fed the way Lambda feeds them (moto: a fake SQS and SSM in this process).

  * A record that works is not reported: Lambda deletes it.
  * A temporary error reports the record failed and sets its visibility, so it comes back after 10 s / 20 s / 40 s.
  * Any other error reports it failed too (SQS tries again, then the dead-letter queue).
  * The metrics leave as CloudWatch EMF lines, labels as dimensions, never an id.
  * The two secrets are read from SSM Parameter Store by name.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.conftest import as_user


def _receive(sqs, url) -> list[dict]:
    """What Lambda's poller hands the function: the SQS messages as event records."""
    got = sqs.receive_message(QueueUrl=url, MaxNumberOfMessages=10, AttributeNames=["All"]).get("Messages", [])
    arn = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
    return [{"messageId": m["MessageId"], "receiptHandle": m["ReceiptHandle"], "body": m["Body"],
             "attributes": m["Attributes"], "eventSourceARN": arn} for m in got]


def _eway_bill() -> bytes:
    e = json.loads(Path("demo-data/files/0001_ewaybill.json").read_text(encoding="utf-8"))
    e.update(ewbNo=899999900002, docNo="TI99902")
    e["VehiclListDetails"] = [{"vehicleNo": "KA01ZZ9002"}]
    return json.dumps(e).encode()


def test_a_record_that_works_is_not_reported_and_sends_the_next_step(api, fake_aws):
    from app.workers.lambdas import sqs_handler

    sqs, urls = fake_aws
    r = api.post("/batches", files=[("files", ("lambda_ewaybill.json", _eway_bill(), "application/json"))],
                 data={"name": "lambda", "priority": "bulk"}, headers=as_user("meera"))
    assert r.status_code == 202, r.text
    records = _receive(sqs, urls[("reader", "bulk")])
    assert len(records) == 1
    assert sqs_handler({"Records": records}) == {"batchItemFailures": []}
    [group] = _receive(sqs, urls[("agent", "bulk")])
    assert sqs_handler({"Records": [group]}) == {"batchItemFailures": []}
    assert api.get(f"/batches/{r.json()['id']}").json()["status"] == "done"


def test_a_temporary_error_comes_back_after_its_wait(fake_aws, monkeypatch):
    from app.services.pipeline import TemporaryError
    from app.workers import jobs, queue
    from app.workers.lambdas import sqs_handler

    sqs, urls = fake_aws

    def busy(_arg, last_try=False):
        raise TemporaryError("429 too many requests")

    monkeypatch.setitem(jobs.JOBS, "read_file", busy)
    queue.send("read_file", 1, "normal")
    [record] = _receive(sqs, urls[("reader", "normal")])
    assert sqs_handler({"Records": [record]}) == {"batchItemFailures": [{"itemIdentifier": record["messageId"]}]}
    # the handler set its visibility to 10 s: hidden for now, back after the wait
    assert _receive(sqs, urls[("reader", "normal")]) == []


def test_any_other_error_is_reported_too(fake_aws, monkeypatch):
    from app.workers import jobs, queue
    from app.workers.lambdas import sqs_handler

    sqs, urls = fake_aws

    def broken(_arg, last_try=False):
        raise KeyError("a bug")

    monkeypatch.setitem(jobs.JOBS, "group_batch", broken)
    queue.send("group_batch", 1, "urgent")
    [record] = _receive(sqs, urls[("agent", "urgent")])
    assert sqs_handler({"Records": [record]})["batchItemFailures"] == [{"itemIdentifier": record["messageId"]}]


@pytest.mark.parametrize("count,wait", [(1, 10), (2, 20), (3, 40), (20, 43_200)])
def test_retry_waits(count, wait):
    from app.workers.lambdas import retry_delay_s

    assert retry_delay_s(count) == wait


def test_queue_url_from_its_arn():
    from app.workers.lambdas import queue_url

    assert queue_url("arn:aws:sqs:ap-south-1:123456789012:crossexam-reader-normal") == \
        "https://sqs.ap-south-1.amazonaws.com/123456789012/crossexam-reader-normal"


def test_metrics_leave_as_emf_lines():
    from opentelemetry.sdk.metrics import Counter, Histogram, MeterProvider
    from opentelemetry.sdk.metrics.export import AggregationTemporality, InMemoryMetricReader

    from app.observability.metrics import emf_lines

    delta = AggregationTemporality.DELTA
    reader = InMemoryMetricReader(preferred_temporality={Counter: delta, Histogram: delta})
    m = MeterProvider(metric_readers=[reader]).get_meter("test")
    m.create_counter("crossexam.llm.calls").add(2, {"agent": "extractor", "ok": True})
    m.create_histogram("crossexam.task.duration", unit="s").record(1.5, {"task": "crossexam.read_file"})
    lines = [json.loads(x) for x in emf_lines(reader.get_metrics_data(), "CrossExam", 1_700_000_000_000)]
    calls = next(x for x in lines if "crossexam.llm.calls" in x)
    assert calls["crossexam.llm.calls"] == 2 and calls["agent"] == "extractor" and calls["ok"] == "true"
    meta = calls["_aws"]["CloudWatchMetrics"][0]
    assert meta["Namespace"] == "CrossExam" and meta["Dimensions"] == [["agent", "ok"]]
    assert calls["_aws"]["Timestamp"] == 1_700_000_000_000
    dur = {k: v for x in lines for k, v in x.items() if k.startswith("crossexam.task.duration")}
    assert dur == {"crossexam.task.duration.count": 1, "crossexam.task.duration.sum": 1.5}
    # DELTA: a second export reports only what happened since the first
    assert emf_lines(reader.get_metrics_data(), "CrossExam", 0) == []


def test_secrets_are_read_from_ssm_by_name(monkeypatch):
    from moto import mock_aws

    from app.config import Settings

    for k, v in {"AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test", "AWS_DEFAULT_REGION": "ap-south-1"}.items():
        monkeypatch.setenv(k, v)
    with mock_aws():
        import boto3

        ssm = boto3.client("ssm")
        ssm.put_parameter(Name="/crossexam/db-password", Value="p@ss:w/rd#1", Type="SecureString")
        ssm.put_parameter(Name="/crossexam/openrouter-api-key", Value="sk-test", Type="SecureString")
        s = Settings(storage_backend="local", db_host="db.example", db_password_parameter="/crossexam/db-password",
                     openrouter_api_key_parameter="/crossexam/openrouter-api-key")
    assert s.db_password == "p@ss:w/rd#1" and s.openrouter_api_key == "sk-test"
    assert "p%40ss%3Aw%2Frd%231@db.example" in s.database_url
