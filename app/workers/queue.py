"""Where work is sent: Amazon SQS, one message per piece of work.

The rest of the code only says WHAT should happen next and how urgent it is:

    queue.send("read_file", item_id, "normal")

Two pools, three priorities each, so six queues:

    reader.urgent  reader.normal  reader.bulk     read_file
    agent.urgent   agent.normal   agent.bulk      group_batch, investigate_pack, resolve_pack, sweep

Each is its own SQS queue; SQS_QUEUE_URL_TEMPLATE gives their addresses, e.g.
https://sqs.ap-south-1.amazonaws.com/<account>/crossexam-{pool}-{priority}. A Lambda trigger reads each queue
(app/workers/runner.py runs the message).

A message: {"task", "arg", "priority", "headers"}. The headers carry when it was sent, the request that
started it, and the sender's trace, so a file's log lines and trace lead back to the upload.

What SQS does not give, and what that means:
  * strict priority: each queue has its own Lambda trigger with its own maximum concurrency, so urgent work
    gets a bigger share of the readers, not all of them.
  * the age of the oldest message: SQS reports it to CloudWatch (ApproximateAgeOfOldestMessage), not through
    the queue's attributes, so numbers() leaves oldest_s empty. The database's own waiting times stay.

Tests swap the backend for one in memory with use() (tests/conftest.py).
"""

from __future__ import annotations

import json
import time

from app.config import settings

POOLS = ("reader", "agent")
PRIORITIES = ("urgent", "normal", "bulk")
TASKS = {"read_file": "reader", "group_batch": "agent", "investigate_pack": "agent", "resolve_pack": "agent",
         "sweep": "agent"}


class QueueUnavailable(Exception):
    """The queue could not be reached. The work is in the database already; the sweeper sends it later."""


def name(pool: str, priority: str) -> str:
    if pool not in POOLS or priority not in PRIORITIES:
        raise ValueError(f"no queue {pool}.{priority}")
    return f"{pool}.{priority}"


def message(task: str, arg: int, priority: str, attempt: int = 1) -> dict:
    """A message's body, with its headers: when it was sent, the request that started it, the sender's trace."""
    from app.observability import logging as obs
    from app.observability.tracing import inject

    if task not in TASKS:
        raise ValueError(f"unknown task {task!r}")
    name(TASKS[task], priority)
    headers: dict = {"sent_at": time.time()}
    rid = obs.context().get("request_id")
    if rid:
        headers["request_id"] = rid
    inject(headers)
    # attempt: which try this message starts (1 = the first). A job retried by being sent again (the agents in
    # AgentCore Runtime) carries its count here; SQS's own redeliveries add their receive count on top.
    return {"task": task, "arg": arg, "priority": priority, "attempt": attempt, "headers": headers}


class SqsQueue:
    def __init__(self):
        import boto3

        self.sqs = boto3.client("sqs", endpoint_url=settings.sqs_endpoint_url or None)

    def url(self, pool: str, priority: str) -> str:
        name(pool, priority)
        return settings.sqs_queue_url_template.format(pool=pool, priority=priority)

    def _call(self, fn, **kw):
        from botocore.exceptions import BotoCoreError, ClientError

        try:
            return fn(**kw)
        except (BotoCoreError, ClientError) as e:
            raise QueueUnavailable(f"{type(e).__name__}: {e}") from e

    def send(self, task: str, arg: int, priority: str, attempt: int = 1, delay_s: int = 0) -> None:
        body = message(task, arg, priority, attempt)
        self._call(self.sqs.send_message, QueueUrl=self.url(TASKS[task], priority), MessageBody=json.dumps(body),
                   DelaySeconds=max(0, min(int(delay_s), 900)))  # SQS delays a message by at most 15 minutes

    def waiting(self, pool: str, priority: str) -> int:
        """Messages waiting to be taken. The ones a Lambda holds right now (in flight) are not counted."""
        a = self._call(self.sqs.get_queue_attributes, QueueUrl=self.url(pool, priority),
                       AttributeNames=["ApproximateNumberOfMessages"])
        return int(a["Attributes"]["ApproximateNumberOfMessages"])

    def numbers(self) -> dict[str, dict]:
        return {name(pool, p): {"waiting": self.waiting(pool, p), "oldest_s": None}
                for pool in POOLS for p in PRIORITIES}

    def ping(self) -> None:
        self.waiting("reader", "normal")


_backend = None


def backend():
    global _backend
    if _backend is None:
        _backend = SqsQueue()
    return _backend


def use(b) -> None:
    """Put another backend in place (the tests' queue in memory), or None for SQS again."""
    global _backend
    _backend = b


def send(task: str, arg: int, priority: str, attempt: int = 1, delay_s: int = 0) -> None:
    """Send work. attempt and delay_s: for a job that sends itself again after a temporary error."""
    backend().send(task, arg, priority, attempt, delay_s)
