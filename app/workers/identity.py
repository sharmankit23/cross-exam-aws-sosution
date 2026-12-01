"""The model key for the agents, from AgentCore Identity: what the Runtime server does before it starts a job.

    agent Lambda ──InvokeAgentRuntime──► Runtime ──POST /invocations (+ WorkloadAccessToken header, if sent)──► here
        here ──GetResourceApiKey(workload token, "crossexam-openrouter")──► Identity's token vault ──► the key

Why not SSM, as everywhere else: the key is no longer a value the agents' role may read. It sits in Identity's
token vault, and the vault hands it out only to a caller that shows a workload access token: a short-lived proof,
issued by Identity, of WHICH agent is asking. The role still decides who may ask at all (GetResourceApiKey on this
one provider); the token says for which workload. Identity is free when it is used from Runtime or Gateway.

Where the workload token comes from, in this order:
  1. The `WorkloadAccessToken` header on /invocations. Runtime creates a workload identity for every runtime and
     can pass a token for it with each call.
  2. Otherwise this process asks for one itself (GetWorkloadAccessToken) for the workload identity the stack
     creates, `crossexam-agents` (AGENT_WORKLOAD_IDENTITY), with the Runtime's own role.
The log line "model key from AgentCore Identity" says which one was used (`token_from`).

The key is fetched once per process and kept: a Runtime session is one job on its own microVM, so a new key is
in use from the next job on. It goes into settings.openrouter_api_key, where app/llm.py reads it and the log
redaction hides it. Neither the key nor the token is ever logged.
"""

from __future__ import annotations

import threading

from app.config import settings
from app.observability import logging as obs

log = obs.get_logger("app.workers.identity")

HEADER = "WorkloadAccessToken"

_lock = threading.Lock()
_client = None


def enabled() -> bool:
    return bool(settings.openrouter_key_provider) and settings.llm_provider.strip().lower() == "openrouter"


def _identity():
    global _client
    if _client is None:
        import boto3

        _client = boto3.client("bedrock-agentcore")
    return _client


def load_model_key(headers) -> None:
    """Make sure this process has the model key. Raises if Identity does not give it (then no job starts)."""
    if not enabled():
        return
    with _lock:
        if settings.openrouter_api_key:
            return
        token, token_from = headers.get(HEADER), "runtime"
        if not token:
            if not settings.agent_workload_identity:
                raise RuntimeError(f"no {HEADER} header from Runtime and no AGENT_WORKLOAD_IDENTITY to ask for one")
            token = _identity().get_workload_access_token(
                workloadName=settings.agent_workload_identity)["workloadAccessToken"]
            token_from = settings.agent_workload_identity
        key = _identity().get_resource_api_key(
            workloadIdentityToken=token, resourceCredentialProviderName=settings.openrouter_key_provider)["apiKey"]
        if not key.strip():
            raise RuntimeError(f"AgentCore Identity returned an empty key for {settings.openrouter_key_provider}")
        settings.openrouter_api_key = key.strip()
        log.info("model key from AgentCore Identity", provider=settings.openrouter_key_provider, token_from=token_from)
