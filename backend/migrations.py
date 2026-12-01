"""Forward schema migration for existing databases.

`Base.metadata.create_all()` creates missing tables but never adds columns to
tables that already exist (see docs/develop.md), so each model change that
adds a column ships an entry here. Migrations are pure-ADD and idempotent,
run once at startup after `create_all()`, and apply on both Postgres and
SQLite (the two dialects in the deployment matrix).
"""

import logging

from sqlalchemy import inspect, text
from sqlalchemy import BigInteger, Boolean, Float, Integer, String, JSON

from database import get_engine
from models import Base, Batch, BatchAssignment, UsageRecord  # noqa: F401 — ensure models are registered

logger = logging.getLogger(__name__)


class _Migration:
    def __init__(self, name, table, column, coltype):
        self.name = name
        self.table = table
        self.column = column
        self.coltype = coltype

    def apply(self, conn):
        coltype = self.coltype.compile(dialect=conn.dialect)

        # Postgres has idempotent DDL, so use it rather than check-then-ALTER:
        # with more than one uvicorn worker booting at once, both would see the
        # column missing and the loser of the race would fail on "column
        # already exists".
        if conn.dialect.name == "postgresql":
            conn.execute(text(
                f"ALTER TABLE {self.table} ADD COLUMN IF NOT EXISTS "
                f"{self.column} {coltype}"
            ))
            logger.info("Migration ensured: %s", self.name)
            return

        # SQLite has no IF NOT EXISTS on ADD COLUMN — and no concurrent boot to
        # race with either, so check-then-apply is safe here.
        existing = {c["name"] for c in inspect(conn).get_columns(self.table)}
        if self.column in existing:
            return
        conn.execute(text(
            f"ALTER TABLE {self.table} ADD COLUMN {self.column} {coltype}"
        ))
        logger.info("Migration applied: %s", self.name)


MIGRATIONS = [
    _Migration("batches.prompt_tokens", "batches", "prompt_tokens", Integer()),
    _Migration("batches.completion_tokens", "batches", "completion_tokens", Integer()),
    _Migration("batches.total_tokens", "batches", "total_tokens", Integer()),
    # Added with the provider-record snapshot on BatchAssignment. Modelled
    # NOT NULL, but added nullable here: existing rows predate the columns and
    # have nothing to backfill from. Without these, every /workers/poll INSERT
    # raises UndefinedColumn on a database created before they landed — the
    # whole queue stops, because poll is the only path out of "validated".
    _Migration("batch_assignments.org_id",
               "batch_assignments", "org_id", String()),
    _Migration("batch_assignments.worker_hostname",
               "batch_assignments", "worker_hostname", String()),
    # Caller tags on a batch (playground grids group their arms by it).
    _Migration("batches.metadata",
               "batches", "metadata", JSON()),
    # Runtime capabilities (#138): what a runtime advertises, what a batch needs.
    _Migration("worker_runtimes.capabilities",
               "worker_runtimes", "capabilities", JSON()),
    _Migration("worker_runtimes.version",
               "worker_runtimes", "version", String()),
    _Migration("worker_runtimes.empty_inventory_beats",
               "worker_runtimes", "empty_inventory_beats", Integer()),
    _Migration("batches.required_capabilities",
               "batches", "required_capabilities", JSON()),
    # Registry schema (#116): model-level capabilities and upstream lineage.
    # The serving_profiles / catalog_artifact_files tables need no entry —
    # new tables come from create_all().
    _Migration("model_catalog.capabilities",
               "model_catalog", "capabilities", JSON()),
    _Migration("model_catalog.lineage",
               "model_catalog", "lineage", String()),
    # Reconciliation (#116): which catalogue entry a worker row's hash
    # verified against. Added without the FK constraint on existing
    # databases (pure-ADD); create_all builds it with the FK on fresh ones.
    _Migration("runtime_models.catalog_id",
               "runtime_models", "catalog_id", String()),
    # Auto-adopt (#116): runtime-reported details per worker model row.
    _Migration("runtime_models.details",
               "runtime_models", "details", JSON()),
    # Auto-adopt (#116): artifact size for vram estimates; who adopted an entry.
    _Migration("runtime_models.size_bytes",
               "runtime_models", "size_bytes", BigInteger()),
    _Migration("model_catalog.adopted_by",
               "model_catalog", "adopted_by", String()),
    # vLLM identity (#116 step 4): shard list per worker model row.
    _Migration("runtime_models.files",
               "runtime_models", "files", JSON()),
    # Multi-name vLLM serving (#124 review): extra served aliases per profile,
    # so one entry can be scheduled on boxes under different --served-model-name.
    _Migration("serving_profiles.runtime_model_ids",
               "serving_profiles", "runtime_model_ids", JSON()),
    # Multi-runtime workers (#126): which runtime `worker.runtimes[0]` names.
    # Modelled NOT NULL, added nullable here — rows predating it have no bundle
    # order to backfill from, and replace-all registration supplies one on the
    # daemon's next start.
    _Migration("worker_runtimes.position",
               "worker_runtimes", "position", Integer()),
    # Free RAM, reported per heartbeat alongside the VRAM fields. Nullable
    # because "unknown" is a real state: rows predate the column, and a
    # platform with no reading reports None rather than 0.
    _Migration("workers.ram_available_gb",
               "workers", "ram_available_gb", Float()),
    # Provider policy (#163). NULL is "no constraint", so existing workers
    # keep scheduling exactly as before.
    _Migration("workers.window_start_min",
               "workers", "window_start_min", Integer()),
    _Migration("workers.window_end_min",
               "workers", "window_end_min", Integer()),
    _Migration("workers.window_tz",
               "workers", "window_tz", String()),
    _Migration("workers.max_batch_prompts",
               "workers", "max_batch_prompts", Integer()),
    # Outbox flag for usage ingestion (sub-issue 4): marks a completed batch
    # as pending ingestion so the sweeper can pick it up.
    _Migration("batches.usage_ingestion_pending",
               "batches", "usage_ingestion_pending", Boolean()),
    # Bounds the sweeper's retries of an ingestion that keeps raising.
    _Migration("batches.usage_ingestion_attempts",
               "batches", "usage_ingestion_attempts", Integer()),
    # Context-aware VRAM fit (#164). NULL falls back to the scalar vram_gb,
    # the default alpha, and the smallest context respectively.
    _Migration("model_catalog.weights_gb",
               "model_catalog", "weights_gb", Float()),
    _Migration("model_catalog.kv_bytes_per_token",
               "model_catalog", "kv_bytes_per_token", Integer()),
    _Migration("worker_runtimes.kv_alpha",
               "worker_runtimes", "kv_alpha", Float()),
    _Migration("batches.context_tokens",
               "batches", "context_tokens", Integer()),
    _Migration("runtime_models.context_limit",
               "runtime_models", "context_limit", Integer()),
    _Migration("runtime_models.context_allocated",
               "runtime_models", "context_allocated", Integer()),
    # Journal resume (#167): a hand-back that made progress keeps its attempt.
    # NULL on existing rows reads as "no progress reported yet".
    _Migration("batches.resume_progress",
               "batches", "resume_progress", Integer()),
    # Requeue affinity (#166). NULL reads as "no worker holds a journal for
    # this batch": the batch ranks and is held for no one.
    _Migration("batches.resume_worker_id",
               "batches", "resume_worker_id", String()),
    _Migration("batches.resume_hold_until",
               "batches", "resume_hold_until", Integer()),
    _Migration("batches.resume_reported_at",
               "batches", "resume_reported_at", Integer()),
    # Finetunable bases: the chat template forge-runner trains with.
    _Migration("model_catalog.chat_template",
               "model_catalog", "chat_template", String()),
    # The template a job trains with, pinned at creation. NULL on rows written
    # before this column, which read the catalogue entry at poll instead.
    _Migration("finetune_jobs.chat_template",
               "finetune_jobs", "chat_template", String()),
]


def ensure_schema(engine=None):
    """Add any columns the deployed database does not have yet.
    Raises on the first failure rather than continuing into a boot that cannot
    serve reads.
    """
    engine = engine or get_engine()

    with engine.connect() as conn:
        existing_tables = set(inspect(conn).get_table_names())

    for m in MIGRATIONS:
        if m.table not in existing_tables:
            continue
        try:
            with engine.begin() as conn:
                m.apply(conn)
        except Exception:
            logger.exception("Schema migration %s failed", m.name)
            raise

    verify_schema(engine)


class SchemaDriftError(RuntimeError):
    """The live database is missing something the models declare."""


def schema_drift(engine=None):
    """Columns and tables the models declare but the database does not have.

    Returns (missing_tables, missing_columns) as sorted lists of names.
    Columns the database has but the models no longer declare are ignored:
    that direction is normal during a rollback and breaks nothing.
    """
    engine = engine or get_engine()
    insp = inspect(engine)
    live_tables = set(insp.get_table_names())

    missing_tables, missing_columns = [], []
    for name, table in Base.metadata.tables.items():
        if name not in live_tables:
            missing_tables.append(name)
            continue
        live = {c["name"] for c in insp.get_columns(name)}
        missing_columns.extend(
            f"{name}.{col.name}" for col in table.columns if col.name not in live
        )
    return sorted(missing_tables), sorted(missing_columns)


def verify_schema(engine=None):
    """Fail the boot if the database is missing anything the models declare.

    MIGRATIONS is maintained by hand, so a model column shipped without an
    entry here is invisible in development — `create_all()` builds it into
    every fresh database — and missing only where the table predates the
    change, which in practice means production alone. The failure then
    surfaces as a 500 from whichever endpoint touches the column first, with
    nothing naming the real cause. `batch_assignments.org_id` /
    `.worker_hostname` stalled every batch in the queue that way.

    Raising here converts that into a deploy that refuses to start and says
    exactly which column is missing.
    """
    missing_tables, missing_columns = schema_drift(engine)
    if not missing_tables and not missing_columns:
        return

    detail = []
    if missing_tables:
        detail.append(f"tables: {', '.join(missing_tables)}")
    if missing_columns:
        detail.append(f"columns: {', '.join(missing_columns)}")
    message = (
        "Database schema is behind the models — " + "; ".join(detail) + ". "
        "Add a _Migration entry in backend/migrations.py for each missing "
        "column (tables come from Base.metadata.create_all)."
    )
    logger.error(message)
    raise SchemaDriftError(message)
