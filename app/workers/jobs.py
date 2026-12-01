"""What each piece of work does, and what it sends on. Each needs only an id: the bytes are in S3, the
state in PostgreSQL. app/workers/runner.py runs one from an SQS message.

    read_file ×N ── the one that finishes the LAST file ──► group_batch
    group_batch ── automatic approval, then every new `investigate` pack ──► investigate_pack
    investigate_pack ── done ──► resolve_pack
    resolve_pack ── stops when a person must answer; POST /resolutions/{id}/answer sends it again
    sweep ── every SWEEP_EVERY_S: sends again what the database expects but no queue holds

A job raises one of TEMPORARY to ask for another try (SQS hands the message out again), and is told
`last_try` when there will be none: then it records the failure instead of raising.

Running any job twice is harmless, which is what makes SQS's "at least once" delivery safe:
  * read_item skips finished files and takes a file only when its lease is free (claim_item);
  * claim_finish answers "yes" to exactly one caller, so a batch is grouped once;
  * finish_batch does nothing for a batch already done;
  * investigations and resolutions have leases of their own;
  * a model answer a file already received comes from llm_cache, not from a new, paid call.
"""

from __future__ import annotations

import logging

from sqlalchemy import text

from app.config import settings
from app.db.models import Batch
from app.db.session import session
from app.services import auto_approve, resolutions
from app.services.pipeline import (TemporaryError, claim_finish, find_stale, find_stale_investigations, finish_batch,
                                   mark_investigations_resent, mark_resent, read_item, request_investigations,
                                   run_investigation)
from app.workers import queue

log = logging.getLogger(__name__)

TEMPORARY = (TemporaryError, resolutions.TemporaryResolutionError)  # "try again later"


def read_file(item_id: int, last_try: bool = False) -> None:
    with session() as s:
        item = read_item(s, item_id, last_try=last_try)
        batch_id, priority = item.batch_id, item.batch.priority
        if claim_finish(s, batch_id):  # true for exactly one reader: the one that finished the last file
            queue.send("group_batch", batch_id, priority)


def group_batch(batch_id: int, last_try: bool = False) -> None:
    with session() as s:
        batch = finish_batch(s, batch_id)
        auto_approve.run(s)  # clean shipments within the limit, approved by `system`
        if settings.auto_investigate:  # every `investigate` pack that is new or changed
            enqueue_investigations(request_investigations(s, batch.priority), batch.priority)


def investigate_pack(investigation_id: int, last_try: bool = False) -> None:
    """The agents investigate one pack. When they are done, the resolver is asked for a proposal."""
    with session() as s:
        inv = run_investigation(s, investigation_id, last_try=last_try)
        if inv is not None and inv.status == "done" and settings.auto_investigate:
            res_id = resolutions.request_resolution(s, inv.pack, inv.priority)
            if res_id:
                queue.send("resolve_pack", res_id, inv.priority)


def resolve_pack(resolution_id: int, last_try: bool = False) -> None:
    """Start the resolver agent, or resume it from its checkpoint after a person answered."""
    with session() as s:
        resolutions.run_resolution(s, resolution_id, last_try=last_try)


def sweep(_arg: int = 0, last_try: bool = False) -> dict:
    """The sweeper: find work the database expects whose message may be lost, and send it
    again. A file is re-sent only while its queue is EMPTY: if messages still wait there, the file's own
    may be among them (a month-end backlog), and a copy would only make the queue longer."""
    q = queue.backend()
    waiting: dict[str, int] = {}

    def empty(pool: str, priority: str) -> bool:
        key = queue.name(pool, priority)
        if key not in waiting:
            waiting[key] = q.waiting(pool, priority)
        return waiting[key] == 0

    files, batches, held = [], 0, 0
    with session() as s:
        stale = find_stale(s)
        for item_id, priority in stale.files:
            if empty("reader", priority):
                files.append((item_id, priority))
            else:
                held += 1
        mark_resent(s, [i for i, _ in files])  # first: the wait starts over even if a send fails
        for item_id, priority in files:
            q.send("read_file", item_id, priority)
        for batch_id, priority in stale.ready:
            if claim_finish(s, batch_id):  # the same one-winner question the readers ask
                q.send("group_batch", batch_id, priority)
                batches += 1
        for batch_id, priority in stale.grouping:
            if empty("agent", priority):  # same rule: its message may still be waiting there
                q.send("group_batch", batch_id, priority)
                batches += 1
        # investigations whose message was lost, and investigate packs nobody asked about yet
        invs = [(i, p) for i, p in find_stale_investigations(s) if empty("agent", p)]
        mark_investigations_resent(s, [i for i, _ in invs])
        for inv_id, priority in invs:
            q.send("investigate_pack", inv_id, priority)
        new = request_investigations(s) if settings.auto_investigate else []
        enqueue_investigations(new, "normal")
        # resolutions whose message was lost (started, or resuming after a person answered)
        ress = [(i, p) for i, p in resolutions.find_stale(s) if empty("agent", p)]
        if ress:
            s.execute(text("UPDATE resolutions SET updated_at = now() WHERE id = ANY(:ids)"), {"ids": [i for i, _ in ress]})
            s.commit()
        for res_id, priority in ress:
            q.send("resolve_pack", res_id, priority)
    found = {"files_resent": len(files), "batches_regrouped": batches, "files_held_queue_busy": held,
             "investigations_sent": len(invs) + len(new), "resolutions_sent": len(ress)}
    if any(found.values()):
        log.warning("sweep: %s", found)
    return found


JOBS = {"read_file": read_file, "group_batch": group_batch, "investigate_pack": investigate_pack,
        "resolve_pack": resolve_pack, "sweep": sweep}


def run(task: str, arg: int, last_try: bool = False):
    """Run one piece of work by name (app/workers/runner.py, with a message it received)."""
    try:
        job = JOBS[task]
    except KeyError:
        raise ValueError(f"unknown task {task!r}") from None
    return job(arg, last_try=last_try)


# ---------- sending ----------

def enqueue_batch(batch: Batch) -> bool:
    """One read_file per file, on the reader queue of the batch's priority.

    If the queue cannot be reached, the batch is already saved (status `queued`): say so and
    return False instead of failing the upload. The sweeper sends its files once the queue is back.
    """
    try:
        for item in batch.items:
            queue.send("read_file", item.id, batch.priority)
    except queue.QueueUnavailable as e:
        log.warning("queue unreachable: batch %s is saved; the sweeper will queue it (%s)", batch.id, e)
        return False
    return True


def enqueue_investigations(ids: list[int], priority: str) -> None:
    for i in ids:
        queue.send("investigate_pack", i, priority)
