"""One budget of model calls per minute, shared by every Lambda and every agent session (a token bucket).

Why shared: each reader making "only a few" calls is fine until month end, when many run at once and the
provider answers "429 too many requests". A limit inside each process cannot see the others; one shared
bucket can. (One reader alone can use the whole 120 calls a minute.)

The bucket holds up to `capacity` tokens (a short burst) and refills at `rpm` tokens a minute. A model
call takes one token; with none left, it waits for the next one.

It lives in DynamoDB, as one item {bucket, tokens, ts, v}. A taker reads it, does the arithmetic, and
writes it back ONLY IF `v` (a version number) is still what it read: a conditional write. If another
taker wrote first, the write is refused and it reads again. So two takers never spend the same token.
The clock is the taker's own (DynamoDB lends none); AWS keeps Lambda's clocks in step, and `ts` never
moves backwards, so a clock that runs behind only refills a little slower. DynamoDB's TTL (`expires_at`)
removes a bucket nobody used for 10 minutes.

If the table cannot be reached, calls go ahead unlimited, with one warning: a missing limiter must not
stop every reading. The provider's 429s would then show it.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from decimal import Decimal

from app.config import settings

log = logging.getLogger(__name__)

_lock = threading.Lock()
_table = None
_warned = False


class _Unavailable(Exception):
    """The bucket's table could not be reached."""


def _dynamodb_table():
    global _table
    with _lock:
        if _table is None:
            import boto3

            _table = boto3.resource("dynamodb", endpoint_url=settings.dynamodb_endpoint_url or None) \
                .Table(settings.ratelimit_table)
        return _table


def _take(key: str, rate: float, capacity: int) -> int:
    """0 if a token was taken, else the milliseconds until one is there. rate: tokens per millisecond."""
    from botocore.exceptions import BotoCoreError, ClientError

    table = _dynamodb_table()
    for _ in range(20):  # each refused write means someone else took a token just now: read again
        now = int(time.time() * 1000)
        try:
            item = table.get_item(Key={"bucket": key}, ConsistentRead=True).get("Item")
        except (BotoCoreError, ClientError) as e:
            raise _Unavailable(f"{type(e).__name__}: {e}") from e
        tokens = float(item["tokens"]) if item else float(capacity)
        ts = int(item["ts"]) if item else now
        v = int(item["v"]) if item else 0
        now = max(now, ts)  # a clock behind the last writer's: no refill, and ts never moves back
        tokens = min(capacity, tokens + (now - ts) * rate)
        if tokens < 1:
            return math.ceil((1 - tokens) / rate)  # nothing to write: the state stays as it is
        new = {"bucket": key, "tokens": Decimal(str(round(tokens - 1, 6))), "ts": now, "v": v + 1,
               "expires_at": now // 1000 + 600}
        try:
            if item:
                table.put_item(Item=new, ConditionExpression="v = :v", ExpressionAttributeValues={":v": v})
            else:
                table.put_item(Item=new, ConditionExpression="attribute_not_exists(#b)",
                               ExpressionAttributeNames={"#b": "bucket"})
            return 0
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise _Unavailable(f"{type(e).__name__}: {e}") from e
        except BotoCoreError as e:
            raise _Unavailable(f"{type(e).__name__}: {e}") from e
    return 50  # very busy: wait a moment, then try again


def acquire(bucket: str = "llm", rpm: int | None = None, max_wait_s: float = 120.0) -> float:
    """Wait for a token from the shared bucket. Returns the seconds waited.

    Waiting longer than max_wait_s raises TimeoutError, a temporary error, so the work is tried again later
    instead of holding its lease.
    """
    global _warned
    rpm = rpm or settings.llm_requests_per_minute
    capacity = max(1, rpm // 10)  # a burst of about 6 seconds' worth of calls
    started = time.monotonic()
    while True:
        try:
            wait_ms = _take(f"ratelimit:{bucket}", rpm / 60000.0, capacity)
        except _Unavailable as e:
            if not _warned:
                log.warning("rate limiter unavailable, calls are not limited: %s", e)
                _warned = True
            return time.monotonic() - started
        if wait_ms == 0:
            return time.monotonic() - started
        if time.monotonic() - started + wait_ms / 1000 > max_wait_s:
            raise TimeoutError(f"no model-call token within {max_wait_s:.0f} s (limit {rpm}/min)")
        time.sleep(wait_ms / 1000)


def reset() -> None:
    """Forget the table's client (a test that points it at a fake)."""
    global _table, _warned
    with _lock:
        _table = None
        _warned = False
