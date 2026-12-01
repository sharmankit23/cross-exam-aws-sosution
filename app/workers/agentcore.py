"""Hands an agent job to AgentCore Runtime: what the agent Lambda does with investigate_pack and resolve_pack.

    agent queue ──► agent Lambda ──InvokeAgentRuntime──► Runtime: "accepted" ──► the agents run there, in the background

Why not in the Lambda itself: an investigation is a few model calls with thinking in between, minutes of
mostly waiting. Lambda bills that wait and stops at its timeout; a Runtime session runs on its own microVM, for
up to its maximum lifetime, and keeps the job's model calls and tools apart from every other job's.

The call returns as soon as Runtime has accepted the job, so the Lambda (and the SQS message) are done in
seconds. From then on Runtime owns the job: a temporary error there sends the job again with a delay
(runtime_server.py); a Runtime that dies leaves the job's lease to expire, and the sweeper sends it again.
If the call itself fails (throttled, Runtime not reachable), it raises, the Lambda reports the record, and SQS
hands it out again: the usual retry.

Session id: one per job and try, from the job's own name (at least 33 characters, AgentCore's rule). A message
SQS delivers twice reaches the same session; the job's lease makes the second start a no-op.
"""

from __future__ import annotations

import json

from app.config import settings

TASKS = {"investigate_pack", "resolve_pack"}  # the work that runs agents; everything else stays in the Lambda


def runs_in_runtime(task: str) -> bool:
    return bool(settings.agent_runtime_arn) and task in TASKS


def session_id(task: str, arg: int, attempt: int) -> str:
    return f"crossexam-{task.replace('_', '-')}-{int(arg):010d}-try{int(attempt)}"


_client = None


def _agentcore():
    global _client
    if _client is None:
        import boto3

        _client = boto3.client("bedrock-agentcore")
    return _client


def start(body: dict, attempt: int) -> dict:
    """Start the job in Runtime. Returns what Runtime answered ({"status": "accepted", ...})."""
    job = {**body, "attempt": attempt}
    r = _agentcore().invoke_agent_runtime(
        agentRuntimeArn=settings.agent_runtime_arn,
        runtimeSessionId=session_id(body["task"], body.get("arg", 0), attempt),
        payload=json.dumps(job).encode(), contentType="application/json", accept="application/json")
    answer = json.loads(r["response"].read() or b"{}")
    if r.get("statusCode", 200) != 200 or answer.get("status") != "accepted":
        raise RuntimeError(f"AgentCore Runtime did not accept {body['task']} {body.get('arg')}: {answer}")
    return answer
