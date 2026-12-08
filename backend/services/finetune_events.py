"""
Finetune job events and status transitions.

Every status change goes through transition(), so each one is checked
against finetune_contract.VALID_TRANSITIONS, stamps the matching timestamp,
and leaves a line in finetune_events. Neither function commits — callers
own the transaction.

A caller that ends a job (cancel, adapter upload, failure report, the
sweeps) first takes the job's row with lock_job() and decides from what that
returns. Two such writers then run one after the other, and the second sees
the first one's status instead of overwriting it.
"""
import json

from finetune_contract import TERMINAL_STATUSES, can_transition
from models import FinetuneEvent, FinetuneJob, unix_now


class InvalidTransition(ValueError):
    pass


def lock_job(db, job_id: str):
    """The job, re-read under SELECT ... FOR UPDATE, or None if it is gone.

    The lock is held until the caller's commit or rollback. populate_existing
    refreshes an instance already in the session, so the status checked is
    the committed one, not what this request read before it waited.
    """
    return (db.query(FinetuneJob)
            .filter(FinetuneJob.id == job_id)
            .with_for_update()
            .populate_existing()
            .one_or_none())


def emit_event(db, job_id: str, message: str, *, level: str = "info",
               type: str = "message", data: dict | None = None) -> FinetuneEvent:
    event = FinetuneEvent(
        job_id=job_id, level=level, type=type, message=message,
        data=json.dumps(data) if data is not None else None,
    )
    db.add(event)
    return event


def transition(db, job, target: str, message: str | None = None, *, level: str = "info") -> None:
    if not can_transition(job.status, target):
        raise InvalidTransition(f"Cannot move finetune job from '{job.status}' to '{target}'")

    now = unix_now()
    job.status = target
    if target == "queued":
        job.queued_at = now
        job.started_at = None  # a requeued job starts again
    elif target == "running":
        job.started_at = now
    if target in TERMINAL_STATUSES:
        job.finished_at = now

    emit_event(db, job.id, message or f"Job {target}", level=level,
               data={"status": target})
