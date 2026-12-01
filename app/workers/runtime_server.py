"""The AgentCore Runtime server: the agents' jobs, run in the background on Runtime's own microVM.

AgentCore Runtime's contract for a container (ARM64, 0.0.0.0:8080):

    POST /invocations   one job, as JSON: the queue's message ({task, arg, priority, attempt, headers}).
                        Answers at once, {"status": "accepted"}, and runs the job in a thread.
    GET  /ping          {"status": "HealthyBusy"} while a job runs, {"status": "Healthy"} when none does.
                        Runtime keeps a busy session alive past its idle timeout, and ends an idle one after it,
                        so the microVM lives exactly as long as the work.

The model key comes from AgentCore Identity before a job is accepted (app/workers/identity.py); without it the
call answers 503, and the agent Lambda's message goes back to SQS.

The job itself is the same as everywhere: runner.handle() runs it with its log ids, its trace and its duration.

Retries: the SQS message that brought the job is already deleted once Runtime accepted it. So a temporary
error here (rate limit, network, database) sends the job to its queue again, one attempt further on, delayed
10 s, 20 s, 40 s ...; the agent Lambda then hands it to Runtime again. On the last try the job records the
failure itself. If this microVM dies mid-job, the job's lease expires and the sweeper sends it again.
"""

from __future__ import annotations

import logging
import threading
import time

from fastapi import FastAPI, HTTPException, Request

from app.observability import logging as obs
from app.observability import metrics, tracing

log = obs.get_logger("app.workers.runtime")

_lock = threading.Lock()
_running = 0
_changed = int(time.time())


def _busy(delta: int) -> None:
    global _running, _changed
    with _lock:
        before = _running
        _running += delta
        if (before == 0) != (_running == 0):  # only a change of status moves the time (Runtime's rule)
            _changed = int(time.time())


def run(body: dict) -> None:
    """One job, start to end. Never raises: a thread has nobody to raise to."""
    from app.workers import jobs, queue, runner
    from app.workers.lambdas import retry_delay_s

    attempt = runner.attempt_of(body)
    try:
        runner.handle(body)
    except jobs.TEMPORARY as e:
        wait = retry_delay_s(attempt)
        log.warning("temporary error: the job is sent again", task=body["task"], arg=body.get("arg"),
                    attempt=attempt, retry_in_s=wait, error=f"{type(e).__name__}: {e}")
        try:
            queue.send(body["task"], body.get("arg", 0), body.get("priority", "normal"), attempt + 1, wait)
        except Exception as send_error:  # noqa: BLE001 - then the lease expires and the sweeper sends it
            log.warning("could not send the job again; the sweeper will", error=str(send_error))
    except Exception:  # noqa: BLE001 - the job recorded what it could; a crash is logged with its ids
        log.exception("job failed", task=body["task"], arg=body.get("arg"), attempt=attempt)
    finally:
        metrics.flush()
        _busy(-1)


class _StartProbe(logging.Filter):
    """AgentCore opens a connection to every new microVM that is not an HTTP/1.1 request, and uvicorn logs it as
    a warning ("Invalid HTTP request received."): seen once per microVM, always next to the job it started
    (1 Dec 2026: 16 of 16 log streams, one each). It is the platform, not a lost request, so it is logged at
    debug, where it no longer hides real warnings. Only that exact message from uvicorn; everything else stays."""

    MESSAGE = "Invalid HTTP request received."

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name == "uvicorn.error" and record.getMessage() == self.MESSAGE:
            record.levelno, record.levelname = logging.DEBUG, "DEBUG"
            return logging.getLogger().isEnabledFor(logging.DEBUG)
        return True


def quiet_start_probe() -> None:
    """Once per process (adding it twice would be harmless, but is not done)."""
    uv = logging.getLogger("uvicorn.error")
    if not any(isinstance(f, _StartProbe) for f in uv.filters):
        uv.addFilter(_StartProbe())


def create_app() -> FastAPI:
    obs.configure()
    quiet_start_probe()
    metrics.setup()
    tracing.setup()
    app = FastAPI(title="CrossExam agents (AgentCore Runtime)")

    @app.get("/ping")
    def ping() -> dict:
        with _lock:
            return {"status": "HealthyBusy" if _running else "Healthy", "time_of_last_update": _changed}

    @app.post("/invocations")
    async def invocations(request: Request) -> dict:
        from app.workers import agentcore, identity

        body = await request.json()
        if not isinstance(body, dict) or body.get("task") not in agentcore.TASKS:
            raise HTTPException(422, f"this runtime runs {sorted(agentcore.TASKS)}, not {body!r:.80}")
        try:  # the model key, before the job is accepted: no key, no job
            identity.load_model_key(request.headers)
        except Exception as e:  # noqa: BLE001 - not accepted: the agent Lambda reports the record, SQS tries again
            log.warning("no model key from AgentCore Identity", error=f"{type(e).__name__}: {e}")
            raise HTTPException(503, "the model key is not available") from None
        _busy(+1)  # before the thread starts: a ping right after this answer already says busy
        threading.Thread(target=run, args=(body,), name=f"{body['task']}-{body.get('arg')}", daemon=True).start()
        log.info("job accepted", task=body["task"], arg=body.get("arg"), attempt=body.get("attempt", 1))
        return {"status": "accepted", "task": body["task"], "arg": body.get("arg")}

    return app


app = create_app()
