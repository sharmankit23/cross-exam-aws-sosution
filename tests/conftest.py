"""The test setup. No API key, no AWS account, no cost.

  * The model is the scripted fake (LLM_PROVIDER=fake, app/fake_llm.py).
  * The database is `crossexam_test` on the test PostgreSQL (docker-compose.yml), dropped and made again at
    the start of every run.
  * Files go to a temporary folder (S3 has its own tests, against a fake S3: tests/test_storage.py).
  * The queue is in memory (fixture `queue`): the code sends real messages (queue.message(), with their
    headers), and a test runs them with queue.drain(), one at a time in the order they were sent, through
    app/workers/runner.py: the same path an SQS message takes in a Lambda. So a test sees exactly which work
    went to which queue, and nothing runs in the background. SQS itself: tests/test_serverless.py.
  * The rate limiter (DynamoDB) is switched off here: at 120 calls a minute it would make the fake model wait
    about a minute per run. It has its own tests against a fake DynamoDB (tests/test_serverless.py).

Run:  .\\run.ps1 test      (Windows)      ./run.sh test      (macOS / Linux)
"""

from __future__ import annotations

import os
import tempfile
import time
from dataclasses import dataclass, field

import pytest

# ---- settings, BEFORE anything imports `app` (app/config.py reads the environment once) ----

_base_db = os.environ.get("DATABASE_URL", "postgresql+psycopg://crossexam:crossexam@localhost:5432/crossexam")
TEST_DB = os.environ.get("TEST_DATABASE_URL", _base_db.rsplit("/", 1)[0] + "/crossexam_test")
if not TEST_DB.rsplit("/", 1)[1].endswith("_test"):
    raise SystemExit(f"refusing to run the tests on {TEST_DB}: the tests drop their database, "
                     "and its name must end in _test")
os.environ["DATABASE_URL"] = TEST_DB
os.environ["DB_HOST"] = ""  # DB_HOST would build the address from parts and bypass TEST_DB
os.environ["STORAGE_BACKEND"] = "local"
os.environ["LLM_PROVIDER"] = "fake"
os.environ["OPENROUTER_API_KEY"] = ""  # code that would reach the real provider fails instead of paying
os.environ["AUTO_INVESTIGATE"] = "true"
os.environ["STORAGE_DIR"] = tempfile.mkdtemp(prefix="crossexam-test-")
os.environ["METRICS_EXPORTER"] = "memory"  # metrics kept in memory, for the tests to read
os.environ["TRACES_EXPORTER"] = "memory"   # spans too
os.environ["TRACE_URL"] = "http://traces.test/{trace_id}"

import functools  # noqa: E402

from app.agents import ratelimit  # noqa: E402


@functools.wraps(ratelimit.acquire)  # the real one stays reachable: inspect.unwrap(ratelimit.acquire)
def _no_wait(*_a, **_kw) -> float:
    return 0.0


ratelimit.acquire = _no_wait  # see the docstring: no limiter in the story tests


def _recreate_database() -> None:
    import psycopg

    server, name = TEST_DB.replace("postgresql+psycopg://", "postgresql://").rsplit("/", 1)
    with psycopg.connect(f"{server}/postgres", autocommit=True) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        conn.execute(f'CREATE DATABASE "{name}"')


@dataclass
class Sent:
    task: str    # read_file, group_batch ...
    arg: int
    queue: str   # reader.normal ...
    body: dict   # the message, as SQS would carry it


@dataclass
class MemoryQueue:
    """The queue backend in memory. pending: sent, not yet run. drain() runs them like a Lambda would."""
    pending: list[Sent] = field(default_factory=list)
    ran: list[Sent] = field(default_factory=list)

    def send(self, task: str, arg: int, priority: str, attempt: int = 1, delay_s: int = 0) -> None:
        from app.workers import queue

        body = queue.message(task, arg, priority, attempt)
        self.pending.append(Sent(task, arg, queue.name(queue.TASKS[task], priority), body))

    def waiting(self, pool: str, priority: str) -> int:
        return sum(1 for t in self.pending if t.queue == f"{pool}.{priority}")

    def numbers(self) -> dict[str, dict]:
        from app.workers import queue

        now, out = time.time(), {}
        for pool in queue.POOLS:
            for p in queue.PRIORITIES:
                sent = [t.body["headers"]["sent_at"] for t in self.pending if t.queue == f"{pool}.{p}"]
                out[f"{pool}.{p}"] = {"waiting": len(sent), "oldest_s": round(now - min(sent)) if sent else None}
        return out

    def ping(self) -> None:
        pass

    def drain(self, limit: int = 1000) -> list[Sent]:
        from app.workers.runner import handle

        done: list[Sent] = []
        while self.pending:
            if len(done) >= limit:
                raise AssertionError(f"more than {limit} messages: is something sending work forever?")
            t = self.pending.pop(0)
            handle(t.body, receive_count=1)
            done.append(t)
        self.ran += done
        return done


@pytest.fixture(scope="session")
def queue():
    from app.workers import queue as q

    mem = MemoryQueue()
    q.use(mem)
    yield mem
    q.use(None)


@pytest.fixture(scope="session")
def api(queue):
    """The real API (FastAPI's test client: no server, no port), on a fresh test database."""
    _recreate_database()
    from fastapi.testclient import TestClient

    from app.api.main import app

    with TestClient(app) as client:  # runs the API's start-up: migrations, master data
        yield client


def as_user(name: str) -> dict:
    return {"X-User": name}


QUEUE_NAME = "crossexam-{pool}-{priority}"


@pytest.fixture
def fake_aws(monkeypatch, queue):
    """A fake SQS with the six queues and a fake DynamoDB with the bucket table, as Terraform makes them,
    and the settings the Lambdas get. No network, no account. Afterwards the tests' memory queue is back."""
    from moto import mock_aws

    from app.agents import ratelimit
    from app.config import settings
    from app.workers import queue as q

    for k, v in {"AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test", "AWS_DEFAULT_REGION": "ap-south-1"}.items():
        monkeypatch.setenv(k, v)
    with mock_aws():
        import boto3

        sqs = boto3.client("sqs")
        urls = {(pool, p): sqs.create_queue(QueueName=QUEUE_NAME.format(pool=pool, priority=p))["QueueUrl"]
                for pool in q.POOLS for p in q.PRIORITIES}
        boto3.client("dynamodb").create_table(
            TableName=settings.ratelimit_table, BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "bucket", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "bucket", "AttributeType": "S"}])
        monkeypatch.setattr(settings, "sqs_queue_url_template",
                            urls[("reader", "normal")].replace("reader-normal", "{pool}-{priority}"))
        q.use(q.SqsQueue())
        ratelimit.reset()
        yield sqs, urls
        q.use(queue)
        ratelimit.reset()
