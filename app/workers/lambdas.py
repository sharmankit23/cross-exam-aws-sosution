"""The Lambda entry points. One image, three handlers (Terraform names one per function):

    app.workers.lambdas.sqs_handler        the reader and agent functions: one SQS record at a time; the agent
                                           function hands investigations and resolutions to AgentCore Runtime
                                           (app/workers/agentcore.py) and runs the rest itself
    app.workers.lambdas.sweep_handler      every SWEEP_EVERY_S (EventBridge): sends lost work again
    app.workers.lambdas.monitor_handler    every minute (EventBridge): the system's numbers as metrics
    app.workers.lambdas.tool_handler       the agents' tools, called by AgentCore Gateway (app/agents/gateway.py)

The image is the app's own (Dockerfile); awslambdaric, Lambda's runtime interface client, runs the handler
(the function's ENTRYPOINT is `python -m awslambdaric`, its CMD the handler's name).

Retries (sqs_handler):
  * the work succeeded: the record is not reported, and Lambda deletes it from the queue.
  * a temporary error (rate limit, network, database): the record is reported failed (ReportBatchItemFailures),
    so SQS hands it out again, and its visibility is set to 10 s, 20 s, 40 s ... so it comes back after that
    wait instead of after the full visibility timeout.
  * on the last try (receive count above TASK_MAX_RETRIES) the job records the failure itself and returns,
    so the message is deleted. Only a message that keeps crashing in a way the job cannot record goes on to
    the queue's dead-letter queue (maxReceiveCount, Terraform), where an alarm sees it.

Metrics: written as EMF lines at the end of each invocation (METRICS_EXPORTER=emf). A Lambda may be frozen the
moment it returns, so nothing is left for later.
"""

from __future__ import annotations

import json

from app.observability import logging as obs
from app.observability import metrics, tracing

log = obs.get_logger("app.workers.lambdas")
_ready = False


def _start() -> None:
    """Once per process (a cold start): logs, metrics, traces."""
    global _ready
    if not _ready:
        obs.configure()
        metrics.setup()
        tracing.setup()
        _ready = True


def retry_delay_s(receive_count: int) -> int:
    """How long a message waits before its next try: 10 s, 20 s, 40 s ..."""
    return min(10 * 2 ** max(receive_count - 1, 0), 43_200)  # SQS's longest visibility: 12 hours


def queue_url(arn: str) -> str:
    """arn:aws:sqs:<region>:<account>:<name> -> the queue's URL."""
    _, _, _, region, account, name = arn.split(":", 5)
    return f"https://sqs.{region}.amazonaws.com/{account}/{name}"


def _delay(record: dict, seconds: int) -> None:
    from app.workers import queue

    try:
        queue.backend().sqs.change_message_visibility(QueueUrl=queue_url(record["eventSourceARN"]),
                                                      ReceiptHandle=record["receiptHandle"], VisibilityTimeout=seconds)
    except Exception as e:  # noqa: BLE001 - then it simply comes back after the full visibility timeout
        log.warning("could not set the retry wait", error=f"{type(e).__name__}: {e}")


def sqs_handler(event: dict, _context=None) -> dict:
    from app.workers import agentcore, jobs, runner

    _start()
    failures = []
    for record in event.get("Records", []):
        count = int(record.get("attributes", {}).get("ApproximateReceiveCount", "1"))
        try:
            body = json.loads(record["body"])
            if agentcore.runs_in_runtime(body["task"]):  # the agents: handed to AgentCore Runtime, back in seconds
                attempt = runner.attempt_of(body, count)
                agentcore.start(body, attempt)
                log.info("handed to AgentCore Runtime", task=body["task"], arg=body.get("arg"), attempt=attempt,
                         session=agentcore.session_id(body["task"], body.get("arg", 0), attempt),
                         request_id=(body.get("headers") or {}).get("request_id"))
            else:
                runner.handle(body, receive_count=count)
        except jobs.TEMPORARY as e:
            wait = retry_delay_s(count)
            log.warning("temporary error: the message comes back later", message_id=record["messageId"],
                        attempt=count, retry_in_s=wait, error=f"{type(e).__name__}: {e}")
            _delay(record, wait)
            failures.append({"itemIdentifier": record["messageId"]})
        except Exception:  # noqa: BLE001 - reported failed: SQS tries again, then the dead-letter queue
            log.exception("message failed", message_id=record["messageId"], attempt=count)
            failures.append({"itemIdentifier": record["messageId"]})
    metrics.flush()
    return {"batchItemFailures": failures}


def sweep_handler(_event=None, _context=None) -> dict:
    from app.workers import runner

    _start()
    try:
        return runner.handle({"task": "sweep", "arg": 0, "headers": {}})
    finally:
        metrics.flush()


def monitor_handler(_event=None, _context=None) -> dict:
    from app.observability import monitor

    _start()
    snap = monitor.publish()
    return {pool: v["verdict"] for pool, v in snap["pools"].items()}


# ---------- the agents' tools, behind AgentCore Gateway ----------
#
# Gateway calls this function with the tool's arguments as the event, and the tool's name in the context:
# client_context.custom["bedrockAgentCoreToolName"] = "<target>___<tool>". The answer is JSON; Gateway hands it to
# the agent as the tool's result.
#
# Code checks, here, what the model can never pass and never skip:
#   * pack_id is the run's own (added by the agent's code, not the model's) and names a shipment that exists;
#     every tool reads only that shipment's papers (paper() refuses another's);
#   * resolution_id belongs to that shipment;
#   * draft_supplier_email writes only the exact subject and body a person approved (or edited) for this
#     resolution. Anything else is refused, and the refusal is in the audit log.

def tool_name(context) -> str:
    custom = getattr(getattr(context, "client_context", None), "custom", None) or {}
    full = custom.get("bedrockAgentCoreToolName", "")
    return full.split("___", 1)[1] if "___" in full else full


def tool_handler(event: dict, context=None) -> dict:
    _start()
    try:
        return _run_tool(tool_name(context), dict(event or {}))
    finally:
        metrics.flush()


def _approved(resolution, subject: str, body: str) -> str:
    """Who approved exactly this email for this resolution ("" if nobody did)."""
    for h in reversed(resolution.history or []):
        if (h.get("action") == "draft_supplier_email" and h.get("decision") in ("approve", "edit") and h.get("by")
                and (h.get("args") or {}).get("subject") == subject and (h.get("args") or {}).get("body") == body):
            return h["by"]
    return ""


def _run_tool(name: str, args: dict) -> dict:
    from app.agents import resolver
    from app.agents.tools import tools_for
    from app.db.models import Pack, Resolution
    from app.db.session import session
    from app.services import audit

    try:
        pack_id = int(args.pop("pack_id"))
    except (KeyError, TypeError, ValueError):
        return {"error": "pack_id is missing"}
    with session() as s:
        if s.get(Pack, pack_id) is None:
            return {"error": f"there is no shipment {pack_id}"}
        if name in resolver.GATED:
            try:
                res_id = int(args.pop("resolution_id"))
            except (KeyError, TypeError, ValueError):
                return {"error": "resolution_id is missing"}
            res = s.get(Resolution, res_id)
            if res is None or res.pack_id != pack_id:
                return {"error": f"resolution {res_id} is not about shipment {pack_id}"}
            if name == "draft_supplier_email" and not _approved(res, args.get("subject"), args.get("body")):
                audit.refused(actor=audit.SYSTEM, action="email.queue", object_type="resolution", object_id=res_id,
                              pack_id=pack_id, reason="no person approved this exact email")
                log.warning("tool refused: email not approved", pack_id=pack_id, resolution_id=res_id)
                return {"error": "no person approved this exact email for this shipment: it was not put in the outbox"}
            tools = {t.name: t for t in resolver.gated_tools(pack_id, res_id, local=True)}
        else:
            tools = tools_for(pack_id, local=True)
    if name not in tools:
        return {"error": f"there is no tool {name!r}"}
    try:
        text = tools[name].invoke(args)
    except Exception as e:  # noqa: BLE001 - wrong arguments, or the tool failed: the agent reads why
        log.warning("tool failed", tool=name, pack_id=pack_id, error=f"{type(e).__name__}: {e}"[:300])
        return {"error": f"{name} failed: {type(e).__name__}"}
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        value = None
    return value if isinstance(value, dict) else {"result": text}

