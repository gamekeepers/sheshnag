"""
Finetune Picker — job-to-worker matching for LoRA training jobs.

Plays scheduler.py's role for batches, but the fit function is
different: training doesn't care whether a worker already has the base
model loaded in a serving runtime (the engine loads its own copy of the
weights) — it only cares whether the worker has enough VRAM headroom for
training, which runs well above pure inference (base weights + adapter
gradients + optimizer state + activations + fp32 logits).

`_TRAINING_VRAM_MULTIPLIER` is a safety margin over the catalogue's
inference `vram_gb`, calibrated on a measured run: bf16 LoRA on Qwen2.5-0.5B-Instruct
with the contract defaults (r16 all-linear, seq 1024, micro-batch 1,
gradient checkpointing) peaked at 4.70 GB under LLaMA-Factory (3.87 GB
under Axolotl) against a 1.5 GB inference figure — 3.13x. Most of that
is fp32 logits over Qwen's 152k vocabulary, which does not grow with
parameter count, so 3.2x overestimates for larger bases; that errs on
the side of not scheduling a job that would OOM.
"""
import re

from sqlalchemy import or_

from models import ModelCatalog, OrganizationMembership

_TRAINING_VRAM_MULTIPLIER = 3.2


def visible_catalogue(db, user):
    """The visibility rule /v1/models applies, as a filter on ModelCatalog:
    public entries (org_id NULL) and the entries of orgs the user belongs to.

    None means every entry is in scope — a superadmin, or an internal caller
    with no user to scope to, such as the worker poll path.
    """
    if user is None or user.platform_role == "superadmin":
        return None
    member_org_ids = [m.org_id for m in db.query(OrganizationMembership.org_id).filter(
        OrganizationMembership.user_id == user.id,
    )]
    return or_(ModelCatalog.org_id.is_(None), ModelCatalog.org_id.in_(member_org_ids))


def get_base_model_entry(db, base_model_id: str, user=None):
    """Resolve a finetune job's base model id to an active, enabled,
    HF-sourced catalogue entry. Only source_type='huggingface' entries are
    finetune-eligible — Ollama-library entries are pre-quantized serving
    artifacts, not raw weights a training loop can load.

    An entry `user` cannot see resolves to None, the same answer as an id that
    names nothing: a caller holding another org's private id learns neither
    that it exists nor the source and revision it pins.
    """
    if not base_model_id:
        return None
    query = db.query(ModelCatalog).filter(
        ModelCatalog.id == base_model_id,
        ModelCatalog.source_type == "huggingface",
        ModelCatalog.enabled.is_(True),
        ModelCatalog.status == "active",
    )
    scope = visible_catalogue(db, user)
    if scope is not None:
        query = query.filter(scope)
    return query.first()


_COMMIT_SHA = re.compile(r"[0-9a-f]{40}")


def is_finetunable(entry) -> bool:
    """Would POST /v1/fine_tuning/jobs accept this entry as a base?

    The same checks create applies, in one place for the dashboard to read:
    an active, enabled huggingface entry, pinned to a commit SHA, with a
    curated chat template. Visibility is the caller's to apply.
    """
    return bool(
        entry.source_type == "huggingface"
        and entry.enabled
        and entry.status == "active"
        and _COMMIT_SHA.fullmatch(entry.source_revision or "")
        and entry.chat_template
    )


def trainable_base_entries(db, user=None):
    """Finetune-eligible entries that also have a chat template, i.e. the
    bases forge-runner can actually train. Used to name them in errors.

    Scoped to what `user` may see by the same rule as get_base_model_entry,
    so a refusal names only bases the caller could have named themselves.
    """
    query = db.query(ModelCatalog).filter(
        ModelCatalog.source_type == "huggingface",
        ModelCatalog.enabled.is_(True),
        ModelCatalog.status == "active",
        ModelCatalog.chat_template.isnot(None),
    )
    scope = visible_catalogue(db, user)
    if scope is not None:
        query = query.filter(scope)
    return query.all()


def is_base_model_supported(db, base_model_id: str) -> bool:
    """True if `base_model_id` is a selectable finetune base model."""
    return get_base_model_entry(db, base_model_id) is not None


def training_vram_required(db, base_model_id: str):
    """Estimated VRAM (GB) needed to train against this base model, or
    None if unknown (missing catalogue vram_gb — the fit check then
    skips rather than blocking scheduling on an unknown worker)."""
    entry = get_base_model_entry(db, base_model_id)
    if not entry or not entry.vram_gb:
        return None
    return round(entry.vram_gb * _TRAINING_VRAM_MULTIPLIER, 2)


class FinetunePicker:
    """
    Matches a polling worker to the best available finetune job.

    Filter: worker's free VRAM must fit the job's training VRAM
    requirement (when known). Rank: oldest compatible job (FIFO) — no "already loaded"
    preference, unlike ProviderPicker.
    """

    def find_best_job(self, db, worker, available_jobs):
        if not worker or not available_jobs:
            return None

        # Free VRAM, not total: on a shared card the total says nothing
        # about room for training. forge-runner heartbeats report free memory
        # here; its --min-free-vram-gb check is a second guard, not the only one.
        # None where no heartbeat has reported free memory, which fits any job;
        # 0.0 is a measurement, and a card with nothing free fits nothing.
        vram = worker.vram_available_gb

        for job in available_jobs:
            required = training_vram_required(db, job.base_model_id)
            if required is not None and vram is not None and vram < required:
                continue  # doesn't fit — skip, try the next job
            return job  # oldest compatible (available_jobs is already FIFO-ordered)

        return None


finetune_picker = FinetunePicker()
