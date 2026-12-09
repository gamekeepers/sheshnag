"""
The finetuning job contract — what a finetuning job *is*, written down once
so the API (routers/finetune.py) and the runner (the worker endpoints in
routers/workers.py, and forge-runner behind them) are built against the same
thing. The prose version, with the reasoning, is docs/reference/finetune-contract.md.

Serving on vLLM 0.31.0 sets the limits below. An adapter that cannot be
routed to is not a deliverable, so the job carries exactly the fields serving
needs, and the platform enforces the limits vLLM itself does not:

* `r` above the server's `--max-lora-rank` stops the *whole server* from
  starting, not just that adapter -> ranks are capped at MAX_LORA_RANK.
* vLLM never checks the base model; a shape-identical wrong base loads
  silently and returns garbage with HTTP 200 -> the base is pinned on the
  job (catalogue id + source ref + revision) and checked on the artifact.
* `all-linear` on Qwen2 dense resolves to the seven projection modules
  below and serves cleanly. Embedding / lm_head targets and
  `modules_to_save` are unverified on vLLM's LoRA path, so they are refused.

The training engine is LLaMA-Factory 0.9.5, pinned by image digest below.
"""

# ─── Job lifecycle (mirrors OpenAI's fine_tuning.job statuses) ─────────────

JOB_STATUSES = ("validating_files", "queued", "running", "succeeded", "failed", "cancelled")
TERMINAL_STATUSES = frozenset({"succeeded", "failed", "cancelled"})

VALID_TRANSITIONS = {
    "validating_files": ["queued", "failed", "cancelled"],
    "queued":           ["running", "cancelled"],
    "running":          ["succeeded", "failed", "queued", "cancelled"],  # "queued" = requeue
    "succeeded":        [],
    "failed":           [],
    "cancelled":        [],
}


def can_transition(current: str, target: str) -> bool:
    return target in VALID_TRANSITIONS.get(current, [])


# ─── Limits: who runs jobs, and how much ───────────────────────────────────

# A job holds the GPU for hours, and the card is shared. Statuses that
# count against a limit: everything not finished, since a queued job is
# one the GPU will run.
ACTIVE_STATUSES = ("validating_files", "queued", "running")

# Active jobs one user may hold, and one org across all its members. A create
# over either is refused with 429; cancelling or finishing a job frees a slot.
# Constants for now: GPU-minute accounting comes later.
MAX_ACTIVE_JOBS_PER_USER = 2
MAX_ACTIVE_JOBS_PER_ORG = 4

# A running job older than this fails with `time_limit_exceeded`, and its
# runner is told to stop at its next progress report, as for a cancel. Long
# enough for any job the limits above allow on the menu's bases.
MAX_TRAINING_SECONDS = 8 * 3600


# ─── Training method & engine ──────────────────────────────────────────────

# Only SFT today. DPO/ORPO are confirmed available in the chosen engine
# (LLaMA-Factory `stage: dpo` + `pref_loss: sigmoid|orpo|simpo`) — adding
# them is a new value here plus a preference-pair validator, not a new table.
METHODS = ("supervised",)

ENGINE = "llamafactory"
ENGINE_VERSION = "0.9.5"
ENGINE_IMAGE = (
    "hiyouga/llamafactory@sha256:"
    "c5e769e047a19f9322800c9881a6270557ef0e6682f0145b50b322f8724de6b6"
)

# Chat templates whose LLaMA-Factory 0.9.5 definition has a tool-call format
# (format_function / format_observation / format_tools). `qwen` renders calls
# as Qwen2.5's native <tool_call>{...}</tool_call>, which vLLM's hermes parser
# reads. `zephyr` has none: a tool-calling dataset on it trains on a made-up
# format, so the validator refuses tool datasets on any template not listed.
TOOL_CALLING_TEMPLATES = frozenset({"qwen"})

# ─── LoRA limits that serving imposes ──────────────────────────────────────

# Serving workers start vLLM with `--max-lora-rank MAX_LORA_RANK`. Every rank
# the API accepts must be <= it, or one adapter takes the server down.
# Powers of two only: vLLM sizes its LoRA buffers for the max rank anyway,
# so odd ranks buy nothing.
ALLOWED_LORA_RANKS = (8, 16, 32, 64)
MAX_LORA_RANK = max(ALLOWED_LORA_RANKS)

# What `all-linear` resolves to for Qwen2 dense (and the same set of names
# for Llama-family models). The only target modules proven servable.
SERVABLE_TARGET_MODULES = frozenset({
    "q_proj", "k_proj", "v_proj", "o_proj",
    "gate_proj", "up_proj", "down_proj",
})
ALL_LINEAR = "all-linear"

# ─── Defaults ──────────────────────────────────────────────────────────────

DEFAULT_HYPERPARAMETERS = {
    "n_epochs": 3,
    "batch_size": 16,          # effective batch; the runner picks micro-batch x grad-accum to fit VRAM
    "learning_rate": 2e-4,
    "max_seq_length": 1024,
}
DEFAULT_LORA = {
    "rank": 16,
    "alpha": 32,
    "dropout": 0.05,
    "target_modules": ALL_LINEAR,
}
DEFAULT_SEED = 42


def adapter_unservable_reasons(adapter_config: dict, *, expected_base_ref: str | None) -> list[str]:
    """Check a trained adapter's `adapter_config.json` against what vLLM
    0.31.0 is verified to serve. Returns human-readable reasons; empty list = servable.

    `base_model_name_or_path` is free text with no revision, so a match here
    is necessary but not sufficient — the job's pinned revision is the real
    identity, and serving must load exactly that.
    """
    reasons = []

    if adapter_config.get("peft_type") != "LORA":
        reasons.append(f"peft_type is {adapter_config.get('peft_type')!r}, only 'LORA' is servable")

    r = adapter_config.get("r")
    if not isinstance(r, int) or r < 1 or r > MAX_LORA_RANK:
        reasons.append(f"rank r={r!r} is outside 1..{MAX_LORA_RANK} (serving's --max-lora-rank)")

    targets = adapter_config.get("target_modules")
    if isinstance(targets, str):
        targets = [targets]
    if not targets:
        reasons.append("target_modules is empty")
    else:
        unknown = sorted(set(targets) - SERVABLE_TARGET_MODULES)
        if unknown:
            reasons.append(f"target modules {unknown} are not proven servable "
                           f"(allowed: {sorted(SERVABLE_TARGET_MODULES)})")

    if adapter_config.get("modules_to_save"):
        reasons.append(f"modules_to_save={adapter_config['modules_to_save']!r} is not servable as a LoRA adapter")

    base = adapter_config.get("base_model_name_or_path")
    if expected_base_ref and base != expected_base_ref:
        reasons.append(f"adapter was trained on {base!r}, job's base model is {expected_base_ref!r}")

    return reasons
