"""
Organization-scoped endpoints — dashboard-facing, JWT-authenticated.

Issue #16: Full membership management, invites, self-service, API key CRUD.
"""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from pydantic import BaseModel, EmailStr, Field
from typing import Optional
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from database import get_db
from models import (
    ApiKey, Organization, OrganizationMembership, OrganizationInvite,
    Worker, WorkerRuntime, RuntimeModel, WorkerGpu,
    Batch, BatchAssignment, User, get_org_owner, unix_now,
    generate_org_id, generate_membership_id,
)
from services.batch_validator import MAX_LINES
from auth import (
    get_current_user, generate_api_key, hash_api_key, get_api_key_prefix,
)
import secrets
import logging

logger = logging.getLogger(__name__)

router = APIRouter()

INVITE_EXPIRY_SECONDS = 7 * 24 * 3600  # 7 days


# ─── Request Schemas ────────────────────────────────────────

class InviteRequest(BaseModel):
    email: EmailStr
    role: str = "viewer"   # "owner" | "admin" | "viewer"

class RoleUpdateRequest(BaseModel):
    role: str              # "owner" | "admin" | "viewer"

class CreateOrgRequest(BaseModel):
    name: str

class TransferOwnerRequest(BaseModel):
    new_owner_user_id: str

class CreateApiKeyRequest(BaseModel):
    name: str = "Worker Key"
    key_type: str = "worker"   # "worker" or "personal"


# ─── Helpers ────────────────────────────────────────────────

VALID_ROLES = {"owner", "admin", "viewer"}
VALID_KEY_TYPES = {"worker", "personal"}


def _require_membership(db: Session, user, org_id: str, roles: list | None = None):
    """403 unless the user is a member of the org (optionally with a role)."""
    query = db.query(OrganizationMembership).filter(
        OrganizationMembership.org_id == org_id,
        OrganizationMembership.user_id == user.id,
    )
    if roles:
        query = query.filter(OrganizationMembership.role.in_(roles))
    membership = query.first()

    if not membership and user.platform_role != "superadmin":
        detail = (
            "Only org owner/admin can perform this action"
            if roles else "Not a member of this organization"
        )
        raise HTTPException(status_code=403, detail=detail)
    return membership


def _validate_role(role: str):
    if role not in VALID_ROLES:
        raise HTTPException(status_code=400, detail=f"Invalid role '{role}'. Must be one of: {', '.join(VALID_ROLES)}")


def _count_owners(db: Session, org_id: str) -> int:
    return db.query(OrganizationMembership).filter(
        OrganizationMembership.org_id == org_id,
        OrganizationMembership.role == "owner",
    ).count()


# ─── Existing: List user orgs, API keys, Workers ───────────

@router.get("/orgs")
def list_user_organizations(
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List organizations the current user belongs to."""
    memberships = db.query(OrganizationMembership).filter(
        OrganizationMembership.user_id == user.id
    ).all()

    orgs = []
    for m in memberships:
        org = db.query(Organization).filter(Organization.id == m.org_id).first()
        if org:
            orgs.append({
                "id": org.id,
                "name": org.name,
                "role": m.role,
                "derived_owner_id": get_org_owner(db, org.id),
                "created_at": org.created_at,
            })

    return {"object": "list", "data": orgs}


@router.get("/orgs/{org_id}/api-keys")
def list_org_api_keys(
    org_id: str,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List API keys for an organization. Must be a member."""
    _require_membership(db, user, org_id)

    keys = db.query(ApiKey).filter(
        ApiKey.org_id == org_id,
    ).order_by(ApiKey.created_at.desc()).all()
    return {
        "object": "list",
        "data": [
            {
                "id": k.id,
                "key_prefix": k.key_prefix,
                "name": k.name,
                "key_type": k.key_type,
                "status": k.status,
                "last_used_at": k.last_used_at,
                "expires_at": k.expires_at,
                "created_at": k.created_at,
            }
            for k in keys
        ],
    }


@router.post("/orgs/{org_id}/api-keys")
def create_api_key(
    org_id: str,
    req: CreateApiKeyRequest,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Create a new API key for an organization. Owner/Admin only.
    Returns the raw key ONCE — only the hash is persisted.
    """
    _require_membership(db, user, org_id, roles=["owner", "admin"])

    if req.key_type not in VALID_KEY_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid key_type '{req.key_type}'. Must be one of: {', '.join(VALID_KEY_TYPES)}",
        )

    raw_key = generate_api_key()
    api_key = ApiKey(
        org_id=org_id,
        key_type=req.key_type,
        created_by_user_id=user.id,
        name=req.name,
        key_prefix=get_api_key_prefix(raw_key),
        key_hash=hash_api_key(raw_key),
    )
    db.add(api_key)
    db.commit()
    db.refresh(api_key)

    return {
        "id": api_key.id,
        "api_key": raw_key,
        "key_prefix": api_key.key_prefix,
        "name": api_key.name,
        "key_type": api_key.key_type,
        "org_id": org_id,
        "message": "Save this key now. It cannot be retrieved later.",
    }


@router.delete("/orgs/{org_id}/api-keys/{key_id}")
def revoke_api_key(
    org_id: str,
    key_id: str,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Revoke (deactivate) an API key. Owner/Admin only.

    Refuses revocation when the key is a worker key and any of the org's
    workers are actively processing a job, to prevent orphaning in-flight
    batch assignments that could never report results.
    """
    _require_membership(db, user, org_id, roles=["owner", "admin"])

    api_key = db.query(ApiKey).filter(
        ApiKey.id == key_id,
        ApiKey.org_id == org_id,
    ).first()
    if not api_key:
        raise HTTPException(status_code=404, detail="API key not found")

    if api_key.key_type == "worker":
        busy = db.query(Worker).filter(
            Worker.api_key_id == key_id,
            Worker.activity == "busy",
        ).count()
        if busy > 0:
            raise HTTPException(
                status_code=409,
                detail=f"Cannot revoke: {busy} worker(s) currently processing jobs. Wait for jobs to finish or force-revoke.",
            )

    api_key.status = "revoked"
    api_key.revoked_at = unix_now()
    db.commit()
    return {"detail": "API key revoked", "id": key_id}


@router.post("/orgs/{org_id}/api-keys/regenerate")
def regenerate_org_api_key(
    org_id: str,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Regenerate a worker API key for an organization. Owner/Admin only."""
    _require_membership(db, user, org_id, roles=["owner", "admin"])

    api_key_entry = db.query(ApiKey).filter(
        ApiKey.org_id == org_id,
        ApiKey.key_type == "worker",
        ApiKey.status == "active",
    ).first()
    if not api_key_entry:
        raise HTTPException(status_code=404, detail="No active worker API key found for this org")

    raw_key = generate_api_key()
    api_key_entry.key_prefix = get_api_key_prefix(raw_key)
    api_key_entry.key_hash = hash_api_key(raw_key)
    db.commit()
    db.refresh(api_key_entry)
    return {"api_key": raw_key}


@router.get("/orgs/{org_id}/workers")
def list_org_workers(
    org_id: str,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List workers belonging to an organization. Must be a member."""
    _require_membership(db, user, org_id)

    workers = (
        db.query(Worker)
        .filter(Worker.org_id == org_id)
        .order_by(Worker.created_at.desc())
        .all()
    )
    return {
        "object": "list",
        "data": [
            {
                "id": w.id,
                "hostname": w.hostname,
                "os": w.os,
                "cpu_cores": w.cpu_cores,
                "ram_total_gb": w.ram_total_gb,
                "gpus": [
                    {
                        "index": g.gpu_index, "vendor": g.vendor, "name": g.name,
                        "vram_gb": g.vram_gb, "driver": g.driver, "cuda": g.cuda,
                    }
                    for g in w.gpus
                ],
                "runtimes": [
                    {
                        "type": rt.engine, "endpoint": rt.base_url,
                        "models": [m.name for m in rt.models],
                    }
                    for rt in w.runtimes
                ],
                "status": w.status,
                "activity": w.activity,
                "vram_total_gb": w.vram_total_gb,
                "vram_available_gb": w.vram_available_gb,
                "loaded_models": w.loaded_model_names(),
                "policy": _policy(w),
                "last_heartbeat": w.last_heartbeat,
                "created_at": w.created_at,
            }
            for w in workers
        ],
    }


# ═══════════════════════════════════════════════════════════
# PROVIDER PORTAL (spec §15 — expanded design 2026-08-01)
# ═══════════════════════════════════════════════════════════

class OrgRenameRequest(BaseModel):
    name: str


@router.put("/orgs/{org_id}")
def rename_org(
    org_id: str,
    req: OrgRenameRequest,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Rename an organization. Owner/admin only."""
    _require_membership(db, user, org_id, roles=["owner", "admin"])

    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Organization name cannot be empty")

    org = db.query(Organization).filter(Organization.id == org_id).first()
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found")

    org.name = name
    db.commit()
    return {"id": org.id, "name": org.name}


@router.get("/orgs/{org_id}/batches")
def list_org_served_batches(
    org_id: str,
    limit: int = 100,
    since: Optional[int] = None,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Batches served by this org's workers — provider view (spec §15).

    BatchSummary shape only: metadata, never input files or prompt content.

    `since` bounds `assigned_at` (unix seconds). Anything drawing a time series
    must pass it. Rows come back newest-first, so a bare `limit` drops the
    *oldest* ones — a 14-day chart over a busy org would quietly become a 6-day
    chart with its early days rendered as zero, which reads as "served nothing"
    rather than "not loaded".

    `truncated` says the cap was reached and rows beyond it exist, so a caller
    that hits the ceiling anyway can say so instead of drawing a short window
    under a long label.
    """
    _require_membership(db, user, org_id)

    capped = max(1, min(limit, 500))
    query = (
        db.query(Batch, BatchAssignment, Worker)
        .join(BatchAssignment, BatchAssignment.batch_id == Batch.id)
        .outerjoin(Worker, Worker.id == BatchAssignment.worker_id)
        .filter(BatchAssignment.org_id == org_id)
    )
    if since is not None:
        query = query.filter(BatchAssignment.assigned_at >= since)

    rows = query.order_by(BatchAssignment.assigned_at.desc()).limit(capped).all()
    return {
        "object": "list",
        "truncated": len(rows) == capped,
        "data": [
            {
                "id": b.id,
                "object": "batch",
                "endpoint": b.endpoint,
                "model": b.model,
                "status": b.status,
                "created_at": b.created_at,
                "completed_at": b.completed_at,
                "request_counts": {
                    "total": b.request_counts_total or 0,
                    "completed": b.request_counts_completed or 0,
                    "failed": b.request_counts_failed or 0,
                },
                # Mirrors BatchSummary.usage: absent until ingestion has run.
                "usage": (
                    {
                        "prompt_tokens": b.prompt_tokens,
                        "completion_tokens": b.completion_tokens,
                        "total_tokens": b.total_tokens,
                    }
                    if (
                        b.prompt_tokens is not None
                        or b.completion_tokens is not None
                        or b.total_tokens is not None
                    )
                    else None
                ),
                "worker_id": a.worker_id,
                # Live hostname when the worker still exists, else the name it
                # had when it served the batch.
                "worker_hostname": w.hostname if w else a.worker_hostname,
                "worker_removed": w is None,
                "assigned_at": a.assigned_at,
            }
            for b, a, w in rows
        ],
    }


def _batch_tokens(batch):
    """(prompt, completion, total) once the rollup has landed, else None.

    Restricted to completed batches on purpose. Rollups are written when the
    output file is ingested (§16), so a running batch has no counts *yet* and a
    failed one never will — folding either in as a zero would report "produced
    nothing" for work that is merely unfinished. Any one of the three columns
    being set means ingestion ran, matching BatchOut/BatchSummary.
    """
    if batch.status != "completed":
        return None
    if (batch.prompt_tokens is None and batch.completion_tokens is None
            and batch.total_tokens is None):
        return None
    return (batch.prompt_tokens or 0, batch.completion_tokens or 0, batch.total_tokens or 0)


def _token_bucket():
    return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "counted_jobs": 0}


def _add_tokens(bucket, tokens):
    prompt, completion, total = tokens
    bucket["prompt_tokens"] += prompt
    bucket["completion_tokens"] += completion
    bucket["total_tokens"] += total
    bucket["counted_jobs"] += 1


# Tokens first, requests as the tie-break: once tokens are the headline number
# a list sorted by request count stops naming the top contributor.
def _rank(bucket):
    return (-bucket["total_tokens"], -bucket["requests_completed"])


@router.get("/orgs/{org_id}/stats")
def org_served_stats(
    org_id: str,
    days: int = 7,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Contribution aggregates for the provider portal (spec §15).

    Requests served and tokens produced, split by model and by worker. For a
    provider contributing GPUs the token figure is the meaningful one: request
    sizes vary by orders of magnitude, so a request count says little about
    what the hardware actually did.

    Every bucket carries `counted_jobs` beside its token sums — the number of
    jobs whose rollup had landed. A bucket with jobs but `counted_jobs: 0` has
    not been counted rather than produced nothing, and callers must render the
    two differently.
    """
    _require_membership(db, user, org_id)

    since = unix_now() - max(1, min(days, 365)) * 86400
    rows = (
        db.query(Batch, BatchAssignment, Worker)
        .join(BatchAssignment, BatchAssignment.batch_id == Batch.id)
        .outerjoin(Worker, Worker.id == BatchAssignment.worker_id)
        .filter(BatchAssignment.org_id == org_id, BatchAssignment.assigned_at >= since)
        .all()
    )

    totals = {"jobs": 0, "completed": 0, "failed": 0, "in_progress": 0,
              "requests_completed": 0, **_token_bucket()}
    by_model, by_worker = {}, {}
    for b, _a, w in rows:
        totals["jobs"] += 1
        if b.status in totals:
            totals[b.status] += 1
        reqs = b.request_counts_completed or 0
        totals["requests_completed"] += reqs

        m = by_model.setdefault(
            b.model or "unknown",
            {"jobs": 0, "requests_completed": 0, **_token_bucket()},
        )
        m["jobs"] += 1
        m["requests_completed"] += reqs

        wk = by_worker.setdefault(
            _a.worker_id,
            {
                "hostname": w.hostname if w else _a.worker_hostname,
                "removed": w is None,
                "jobs": 0,
                "requests_completed": 0,
                **_token_bucket(),
            },
        )
        wk["jobs"] += 1
        wk["requests_completed"] += reqs

        tokens = _batch_tokens(b)
        if tokens:
            _add_tokens(totals, tokens)
            _add_tokens(m, tokens)
            _add_tokens(wk, tokens)

    return {
        "window_days": days,
        "totals": totals,
        "by_model": [{"model": k, **v}
                     for k, v in sorted(by_model.items(), key=lambda kv: _rank(kv[1]))],
        "by_worker": [{"worker_id": k, **v}
                      for k, v in sorted(by_worker.items(), key=lambda kv: _rank(kv[1]))],
    }


@router.post("/orgs/{org_id}/workers/{worker_id}/drain")
def drain_worker(
    org_id: str,
    worker_id: str,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Stop routing new jobs to a worker; it finishes its current batch.

    Owner/admin only. Heartbeats preserve the draining state; the sweeper
    still marks a silent draining worker offline.
    """
    _require_membership(db, user, org_id, roles=["owner", "admin"])

    worker = db.query(Worker).filter(Worker.id == worker_id, Worker.org_id == org_id).first()
    if not worker:
        raise HTTPException(status_code=404, detail="Worker not found in this organization")
    if worker.status == "offline":
        raise HTTPException(status_code=409, detail="Worker is offline; nothing to drain")

    worker.status = "draining"
    db.commit()
    return {"id": worker.id, "status": worker.status}


@router.post("/orgs/{org_id}/workers/{worker_id}/undrain")
def undrain_worker(
    org_id: str,
    worker_id: str,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Return a draining worker to the pool. Owner/admin only."""
    _require_membership(db, user, org_id, roles=["owner", "admin"])

    worker = db.query(Worker).filter(Worker.id == worker_id, Worker.org_id == org_id).first()
    if not worker:
        raise HTTPException(status_code=404, detail="Worker not found in this organization")
    if worker.status != "draining":
        raise HTTPException(status_code=409, detail=f"Worker is {worker.status}, not draining")

    worker.status = "online"
    db.commit()
    return {"id": worker.id, "status": worker.status}


class WorkerPolicyRequest(BaseModel):
    """Provider policy for one worker (#163). Only the fields sent change;
    null clears one."""
    window_start: Optional[str] = None   # "HH:MM", local to window_tz
    window_end: Optional[str] = None
    window_tz: Optional[str] = None      # IANA name, e.g. "Asia/Kolkata"
    # No batch file may hold more than MAX_LINES requests, so a larger cap
    # means nothing — and past 2**31 - 1 it would overflow the INTEGER column.
    max_batch_prompts: Optional[int] = Field(None, ge=1, le=MAX_LINES)


def _to_minutes(value: Optional[str], field: str) -> Optional[int]:
    if value is None:
        return None
    try:
        t = datetime.strptime(value, "%H:%M")
    except ValueError:
        t = None
    # strptime takes "9:0" and "18:5" too. Only the zero-padded form is
    # unambiguous, so the parse must round-trip to what was sent.
    if t is None or t.strftime("%H:%M") != value:
        raise HTTPException(status_code=400, detail=f"{field} must be HH:MM, got {value!r}")
    return t.hour * 60 + t.minute


def _to_hhmm(minutes: Optional[int]) -> Optional[str]:
    return None if minutes is None else f"{minutes // 60:02d}:{minutes % 60:02d}"


def _policy(worker) -> dict:
    return {
        "window_start": _to_hhmm(worker.window_start_min),
        "window_end": _to_hhmm(worker.window_end_min),
        "window_tz": worker.window_tz,
        "max_batch_prompts": worker.max_batch_prompts,
    }


@router.patch("/orgs/{org_id}/workers/{worker_id}/policy")
def set_worker_policy(
    org_id: str,
    worker_id: str,
    req: WorkerPolicyRequest,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Set when a worker takes work and how large a batch it accepts.

    Owner/admin only, like drain. The scheduler reads these through
    `can_serve`, so pool capacity moves with them. The window is
    all-or-nothing: after the update start, end and timezone are either all
    set or all clear, and start must differ from end.
    """
    _require_membership(db, user, org_id, roles=["owner", "admin"])

    worker = db.query(Worker).filter(Worker.id == worker_id, Worker.org_id == org_id).first()
    if not worker:
        raise HTTPException(status_code=404, detail="Worker not found in this organization")

    sent = req.model_fields_set
    start = _to_minutes(req.window_start, "window_start") if "window_start" in sent else worker.window_start_min
    end = _to_minutes(req.window_end, "window_end") if "window_end" in sent else worker.window_end_min
    tz = req.window_tz if "window_tz" in sent else worker.window_tz
    if tz is not None:
        try:
            ZoneInfo(tz)
        except (ZoneInfoNotFoundError, ValueError):
            raise HTTPException(status_code=400, detail=f"Unknown timezone {tz!r}")

    window = (start, end, tz)
    if any(v is None for v in window) and any(v is not None for v in window):
        raise HTTPException(
            status_code=400,
            detail="window_start, window_end and window_tz are set together or cleared together",
        )
    if start is not None and start == end:
        raise HTTPException(status_code=400, detail="window_start and window_end must differ")

    worker.window_start_min, worker.window_end_min, worker.window_tz = window
    if "max_batch_prompts" in sent:
        worker.max_batch_prompts = req.max_batch_prompts
    db.commit()
    return {"id": worker.id, "policy": _policy(worker)}


@router.delete("/orgs/{org_id}/workers/{worker_id}")
def remove_worker(
    org_id: str,
    worker_id: str,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Remove an offline worker and its inventory. Owner/admin only.

    Batch assignment history is kept and stays attributed: `batch_assignments`
    holds its own org and hostname snapshot and no foreign key into `workers`,
    so the provider views keep showing this worker's jobs, flagged as served by
    a removed worker.
    """
    _require_membership(db, user, org_id, roles=["owner", "admin"])

    worker = db.query(Worker).filter(Worker.id == worker_id, Worker.org_id == org_id).first()
    if not worker:
        raise HTTPException(status_code=404, detail="Worker not found in this organization")
    if worker.status != "offline":
        raise HTTPException(
            status_code=409,
            detail=f"Worker is {worker.status}; drain it and wait for offline before removing",
        )

    runtime_ids = [rt.id for rt in worker.runtimes]
    if runtime_ids:
        db.query(RuntimeModel).filter(RuntimeModel.runtime_id.in_(runtime_ids)).delete(synchronize_session=False)
        db.query(WorkerRuntime).filter(WorkerRuntime.id.in_(runtime_ids)).delete(synchronize_session=False)
    db.query(WorkerGpu).filter(WorkerGpu.worker_id == worker.id).delete(synchronize_session=False)
    # Assignment rows are left exactly as they are: they carry no foreign key
    # into workers, so nothing blocks the delete and nothing is erased by it.
    db.delete(worker)
    db.commit()
    return {"id": worker_id, "deleted": True}


# ═══════════════════════════════════════════════════════════
# MEMBERSHIP MANAGEMENT (Issue #16)
# ═══════════════════════════════════════════════════════════

# ─── List members ───────────────────────────────────────────

@router.get("/orgs/{org_id}/members")
def list_members(
    org_id: str,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List all members of an organization. Any member can view."""
    _require_membership(db, user, org_id)

    memberships = (
        db.query(OrganizationMembership, User)
        .join(User, User.id == OrganizationMembership.user_id)
        .filter(OrganizationMembership.org_id == org_id)
        .all()
    )

    return {
        "object": "list",
        "data": [
            {
                "user_id": u.id,
                "email": u.email,
                "full_name": u.full_name,
                "role": m.role,
                "membership_id": m.id,
                "joined_at": m.created_at,
            }
            for m, u in memberships
        ],
    }


# ─── Invite a user ─────────────────────────────────────────

@router.post("/orgs/{org_id}/members/invite")
def invite_member(
    org_id: str,
    req: InviteRequest,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Invite a user to the org by email. Owner/Admin only.

    Always creates a tokenized invite: nobody becomes a member until they
    accept it, and the response is the same whether or not the address
    already has an account.
    """
    _require_membership(db, user, org_id, roles=["owner", "admin"])
    _validate_role(req.role)

    # FIX #1: Prevent privilege escalation — only owners can confer owner role
    if req.role == "owner":
        _require_membership(db, user, org_id, roles=["owner"])

    # FIX #4: Case-fold email for consistent matching
    req.email = req.email.strip().lower()

    # Check if already a member
    existing_member = (
        db.query(OrganizationMembership.id)
        .join(User, User.id == OrganizationMembership.user_id)
        .filter(OrganizationMembership.org_id == org_id, User.email == req.email)
        .first()
    )
    if existing_member:
        raise HTTPException(status_code=409, detail="User is already a member of this org")

    # Check for existing pending invite
    existing_invite = db.query(OrganizationInvite).filter(
        OrganizationInvite.org_id == org_id,
        OrganizationInvite.invitee_email == req.email,
        OrganizationInvite.accepted == False,
        OrganizationInvite.expires_at > unix_now(),
    ).first()
    if existing_invite:
        raise HTTPException(status_code=409, detail="A pending invite already exists for this email")

    token = secrets.token_urlsafe(32)
    invite = OrganizationInvite(
        org_id=org_id,
        inviter_id=user.id,
        invitee_email=req.email,
        role=req.role,
        token=token,
        expires_at=unix_now() + INVITE_EXPIRY_SECONDS,
    )
    db.add(invite)
    db.commit()
    db.refresh(invite)

    # Optionally send email
    try:
        from services.email_service import send_email
        import os
        frontend_url = os.getenv("FRONTEND_URL", "http://localhost:3000")
        join_link = f"{frontend_url}/join?token={token}"
        org = db.query(Organization).filter(Organization.id == org_id).first()
        org_name = org.name if org else "an organization"
        sent = send_email(
            req.email,
            f"You're invited to join {org_name} on Sheshnag",
            f"{user.full_name} invited you to join '{org_name}' as {req.role}.\n\n"
            f"Click here to accept: {join_link}\n\n"
            f"This invite expires in 7 days.\n"
            f"If you don't have an account, sign up first, then use the link above.",
        )
        if not sent:
            logger.warning(
                "Failed to send invite email to %s for org %s: send_email returned False",
                req.email,
                org_id,
            )  # Email is best-effort
    except Exception as e:
        logger.warning(
            "Failed to send invite email to %s for org %s: %s",
            req.email,
            org_id,
            e,
        )  # Email is best-effort

    return {
        "status": "invite_sent",
        "invite_id": invite.id,
        "token": token,
        "email": req.email,
        "role": req.role,
        "expires_at": invite.expires_at,
        "message": f"Invite sent to {req.email}",
    }


# ─── List pending invites ──────────────────────────────────

@router.get("/orgs/{org_id}/members/invites")
def list_invites(
    org_id: str,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List pending invites for an organization. Owner/Admin only."""
    _require_membership(db, user, org_id, roles=["owner", "admin"])

    invites = db.query(OrganizationInvite).filter(
        OrganizationInvite.org_id == org_id,
        OrganizationInvite.accepted == False,
    ).order_by(OrganizationInvite.created_at.desc()).all()

    return {
        "object": "list",
        "data": [
            {
                "id": i.id,
                "email": i.invitee_email,
                "role": i.role,
                "token": i.token,
                "inviter_id": i.inviter_id,
                "expires_at": i.expires_at,
                "expired": i.expires_at < unix_now(),
                "created_at": i.created_at,
            }
            for i in invites
        ],
    }


# ─── Revoke an invite ──────────────────────────────────────

@router.delete("/orgs/{org_id}/members/invites/{invite_token}")
def revoke_invite(
    org_id: str,
    invite_token: str,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Revoke a pending invite. Owner/Admin only."""
    _require_membership(db, user, org_id, roles=["owner", "admin"])

    invite = db.query(OrganizationInvite).filter(
        OrganizationInvite.org_id == org_id,
        OrganizationInvite.token == invite_token,
        OrganizationInvite.accepted == False,
    ).first()
    if not invite:
        raise HTTPException(status_code=404, detail="Invite not found or already accepted")

    db.delete(invite)
    db.commit()
    return {"detail": "Invite revoked"}


# ─── Leave org (self-service) ──────────────────────────────
# NOTE: Must be registered BEFORE /{user_id} routes to avoid
# FastAPI matching "me" as a user_id path parameter.

@router.delete("/orgs/{org_id}/members/me")
def leave_organization(
    org_id: str,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Leave an organization. Fails if the caller is the sole Owner."""
    membership = db.query(OrganizationMembership).filter(
        OrganizationMembership.org_id == org_id,
        OrganizationMembership.user_id == user.id,
    ).first()
    if not membership:
        raise HTTPException(status_code=404, detail="You are not a member of this org")

    if membership.role == "owner" and _count_owners(db, org_id) <= 1:
        raise HTTPException(
            status_code=409,
            detail="Cannot leave as sole owner. Transfer ownership first.",
        )

    db.delete(membership)
    db.commit()
    return {"detail": "You have left the organization"}


@router.post("/orgs/{org_id}/members/transfer-owner")
def transfer_ownership(
    org_id: str,
    req: TransferOwnerRequest,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Transfer ownership to another member. Caller becomes admin."""
    caller_membership = _require_membership(db, user, org_id, roles=["owner"])

    # FIX #2: Guard self-transfer — SQLAlchemy identity map would make both
    # references point to the same row, ending up with role="admin" and 0 owners.
    if req.new_owner_user_id == user.id:
        raise HTTPException(status_code=400, detail="You are already the owner")

    target_membership = db.query(OrganizationMembership).filter(
        OrganizationMembership.org_id == org_id,
        OrganizationMembership.user_id == req.new_owner_user_id,
    ).first()
    if not target_membership:
        raise HTTPException(status_code=404, detail="Target user is not a member of this org")

    # Transfer
    target_membership.role = "owner"
    caller_membership.role = "admin"
    db.commit()

    return {
        "detail": "Ownership transferred",
        "new_owner": req.new_owner_user_id,
        "caller_new_role": "admin",
    }


# ─── Update member role ────────────────────────────────────

@router.put("/orgs/{org_id}/members/{user_id}")
def update_member_role(
    org_id: str,
    user_id: str,
    req: RoleUpdateRequest,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Update a member's role. Owner only."""
    _require_membership(db, user, org_id, roles=["owner"])
    _validate_role(req.role)

    membership = db.query(OrganizationMembership).filter(
        OrganizationMembership.org_id == org_id,
        OrganizationMembership.user_id == user_id,
    ).first()
    if not membership:
        raise HTTPException(status_code=404, detail="Member not found")

    # Cannot demote the sole owner
    if membership.role == "owner" and req.role != "owner":
        if _count_owners(db, org_id) <= 1:
            raise HTTPException(status_code=409, detail="Cannot demote the sole owner. Transfer ownership first.")

    membership.role = req.role
    db.commit()
    return {"detail": f"Role updated to {req.role}", "user_id": user_id}


# ─── Remove a member ──────────────────────────────────────

@router.delete("/orgs/{org_id}/members/{user_id}")
def remove_member(
    org_id: str,
    user_id: str,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Remove a member from the org. Owner/Admin only. Cannot remove the sole owner."""
    _require_membership(db, user, org_id, roles=["owner", "admin"])

    membership = db.query(OrganizationMembership).filter(
        OrganizationMembership.org_id == org_id,
        OrganizationMembership.user_id == user_id,
    ).first()
    if not membership:
        raise HTTPException(status_code=404, detail="Member not found")

    if membership.role == "owner" and _count_owners(db, org_id) <= 1:
        raise HTTPException(status_code=409, detail="Cannot remove the sole owner")

    # Admin cannot remove owner
    caller_membership = db.query(OrganizationMembership).filter(
        OrganizationMembership.org_id == org_id,
        OrganizationMembership.user_id == user.id,
    ).first()
    if caller_membership and caller_membership.role == "admin" and membership.role == "owner":
        raise HTTPException(status_code=403, detail="Admin cannot remove an owner")

    db.delete(membership)
    db.commit()
    return {"detail": "Member removed", "user_id": user_id}


# ═══════════════════════════════════════════════════════════
# USER SELF-SERVICE
# ═══════════════════════════════════════════════════════════

@router.get("/me/organizations")
def my_organizations(
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List orgs the current user belongs to (alias of GET /orgs)."""
    memberships = (
        db.query(OrganizationMembership, Organization)
        .join(Organization, Organization.id == OrganizationMembership.org_id)
        .filter(OrganizationMembership.user_id == user.id)
        .all()
    )
    return {
        "object": "list",
        "data": [
            {
                "id": org.id,
                "name": org.name,
                "role": m.role,
                "derived_owner_id": get_org_owner(db, org.id),
                "created_at": org.created_at,
            }
            for m, org in memberships
        ],
    }


@router.post("/me/organizations")
def create_organization(
    req: CreateOrgRequest,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Create a new org. The caller becomes the Owner."""
    org = Organization(name=req.name)
    db.add(org)
    db.flush()

    membership = OrganizationMembership(
        org_id=org.id,
        user_id=user.id,
        role="owner",
    )
    db.add(membership)
    db.commit()
    db.refresh(org)

    return {
        "id": org.id,
        "name": org.name,
        "role": "owner",
        "created_at": org.created_at,
    }





# ═══════════════════════════════════════════════════════════
# INVITE ACCEPTANCE (no membership required)
# ═══════════════════════════════════════════════════════════

@router.post("/orgs/join/{invite_token}")
def accept_invite(
    invite_token: str,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Accept an invite and join the organization."""
    invite = db.query(OrganizationInvite).filter(
        OrganizationInvite.token == invite_token,
        OrganizationInvite.accepted == False,
    ).first()
    if not invite:
        raise HTTPException(status_code=404, detail="Invite not found or already accepted")

    if invite.expires_at < unix_now():
        raise HTTPException(status_code=410, detail="Invite has expired")

    # FIX #4: Case-insensitive email comparison
    if invite.invitee_email.lower() != user.email.lower():
        raise HTTPException(status_code=403, detail="This invite is for a different email address")

    # Check not already a member
    existing = db.query(OrganizationMembership).filter(
        OrganizationMembership.org_id == invite.org_id,
        OrganizationMembership.user_id == user.id,
    ).first()
    if existing:
        invite.accepted = True
        db.commit()
        raise HTTPException(status_code=409, detail="You are already a member of this org")

    # Create membership
    membership = OrganizationMembership(
        org_id=invite.org_id,
        user_id=user.id,
        role=invite.role,
    )
    db.add(membership)
    invite.accepted = True
    invite.invitee_user_id = user.id
    db.commit()

    org = db.query(Organization).filter(Organization.id == invite.org_id).first()
    return {
        "detail": "Invite accepted",
        "org_id": invite.org_id,
        "org_name": org.name if org else None,
        "role": invite.role,
    }


@router.post("/orgs/join/{invite_token}/decline")
def decline_invite(
    invite_token: str,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Decline an invite. Only the invited address can do this."""
    invite = db.query(OrganizationInvite).filter(
        OrganizationInvite.token == invite_token,
        OrganizationInvite.accepted == False,
    ).first()
    if not invite:
        raise HTTPException(status_code=404, detail="Invite not found or already accepted")

    if invite.invitee_email.lower() != user.email.lower():
        raise HTTPException(status_code=403, detail="This invite is for a different email address")

    db.delete(invite)
    db.commit()
    return {"detail": "Invite declined"}


@router.get("/me/invites")
def my_invites(
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List invites the current user has received (by email)."""
    invites = (
        db.query(OrganizationInvite, Organization)
        .join(Organization, Organization.id == OrganizationInvite.org_id)
        .filter(OrganizationInvite.invitee_email == user.email)
        .order_by(OrganizationInvite.created_at.desc())
        .all()
    )

    return {
        "object": "list",
        "data": [
            {
                "id": i.id,
                "org_id": i.org_id,
                "org_name": org.name,
                "role": i.role,
                "token": i.token,
                "accepted": i.accepted,
                "expired": i.expires_at < unix_now(),
                "expires_at": i.expires_at,
                "created_at": i.created_at,
            }
            for i, org in invites
        ],
    }
