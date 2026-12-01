"""Runs one message from the queue: what a Lambda handler calls for each SQS record.

    handle(body, receive_count)

Around the work itself (app/workers/jobs.py) it does what every piece of work needs:
  * its log lines carry its ids: the task, the id it works on, the request that started it, the attempt;
  * it gets a trace of its own, linked to the span that sent it (one trace per piece of work, so a
    month end is not one trace of thousands of spans, and each file's trace still leads back to the upload);
  * its duration is recorded, by task and outcome, and one log line says how it ended.

Retries: SQS hands a message out again when it was not deleted. A temporary error (rate limit, network,
database) is raised, so the Lambda reports the record as failed and SQS returns it after its visibility
timeout. The attempt is the message's own count (`attempt`, for a job that was sent again) plus SQS's
`receive_count` beyond the first; on the last one (TASK_MAX_RETRIES + 1) the job records the failure instead of
raising, so the message is deleted rather than sent to the dead-letter queue.
"""

from __future__ import annotations

import time

from app.config import settings
from app.observability import logging as obs
from app.workers import jobs

ID_NAME = {"read_file": "batch_item_id", "group_batch": "batch_id", "investigate_pack": "investigation_id",
           "resolve_pack": "resolution_id", "sweep": "arg"}
log = obs.get_logger("app.workers")


def is_last_try(attempt: int) -> bool:
    return attempt > settings.task_max_retries


def attempt_of(body: dict, receive_count: int = 1) -> int:
    """Which try this is: the message's own count, plus SQS's redeliveries of it."""
    return int(body.get("attempt", 1)) + max(receive_count, 1) - 1


def handle(body: dict, receive_count: int = 1):
    from app.observability import tracing
    from app.observability.metrics import task_duration

    task, arg, headers = body["task"], body.get("arg", 0), body.get("headers") or {}
    attempt = attempt_of(body, receive_count)
    span_name = f"crossexam.{task}"
    obs.clear()
    obs.bind(task=span_name, request_id=headers.get("request_id"), attempt=attempt,
             **{ID_NAME.get(task, "arg"): arg})
    token = tracing.start_task(span_name, headers, **{ID_NAME.get(task, "arg"): arg,
                                                     "crossexam.attempt": attempt})
    started, state = time.perf_counter(), "SUCCESS"
    try:
        return jobs.run(task, arg, last_try=is_last_try(attempt))
    except jobs.TEMPORARY:
        state = "RETRY"
        raise
    except Exception:
        state = "FAILURE"
        raise
    finally:
        seconds = time.perf_counter() - started
        task_duration.record(seconds, {"task": span_name, "state": state})
        (log.info if state in ("SUCCESS", "RETRY") else log.warning)("task finished", state=state,
                                                                     ms=round(seconds * 1000))
        tracing.end_task(token, state)
        obs.clear()
