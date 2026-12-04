# Finetuning job contract

What a finetuning job **is** on Sheshnag, written down once so the API and the
runner are built against the same thing. Code: `backend/finetune_contract.py`
(constants and limits), `backend/models.py` (tables),
`backend/routers/finetune.py` (user API), `backend/routers/workers.py`
(`/workers/finetune-*`, the runner side), and
`backend/services/finetune_validator.py`.

- **Serving is vLLM 0.31.0.** An artifact you cannot route to is not a
  deliverable. So the job carries what serving needs, and the platform
  enforces what vLLM itself does not check.
- **The engine is LLaMA-Factory 0.9.5**, pinned by image digest in
  `finetune_contract.ENGINE_IMAGE`.

## Shape

It is Sheshnag's own endpoint. It uses the same credentials as `/v1/files` and
`/v1/batches` (a JWT or a personal `gk-` key), the same `/v1/files` upload, and
the same backend. The request and response shapes follow OpenAI's fine-tuning
API on purpose, plus one Sheshnag-specific block: `lora`.

| Route | |
|---|---|
| `POST /v1/fine_tuning/jobs` | create; returns the job in `validating_files` |
| `GET /v1/fine_tuning/jobs?after=&limit=` | list, newest first |
| `GET /v1/fine_tuning/jobs/{id}` | one job |
| `POST /v1/fine_tuning/jobs/{id}/cancel` | cancel; a running job stops at its next progress report |
| `GET /v1/fine_tuning/jobs/{id}/events?after=&limit=` | event log, newest first |
| `GET /v1/fine_tuning/jobs/{id}/artifacts` | adapters (and later checkpoints) with servability verdicts |

```jsonc
// POST /v1/fine_tuning/jobs: everything except model and training_file is optional
{
  "model": "qwen2-5-0-5b-instruct-hf",        // catalogue id, source_type=huggingface
  "training_file": "file-…",                  // uploaded with purpose="fine-tune"
  "validation_file": null,
  "organization_id": null,                    // org whose runners train the job; required if you belong to several
  "suffix": "support-bot",                    // [a-z0-9-], ≤40; folded into fine_tuned_model
  "seed": 42,
  "method": {"type": "supervised"},
  "hyperparameters": {"n_epochs": 3, "batch_size": 16, "learning_rate": 2e-4, "max_seq_length": 1024},
  "lora": {"rank": 16, "alpha": 32, "dropout": 0.05, "target_modules": "all-linear"}
}
```

**Unknown keys are rejected (422), at every level.** A typo'd `lora_rnk` that
was silently dropped would train with the wrong rank, or crash at model load
with an error that never names the key.

`batch_size` is the *effective* batch. The runner chooses micro-batch ×
gradient accumulation to fit the worker's free VRAM. On a shared GPU that is a
runtime fact, not a user choice.

## Lifecycle

```
validating_files ──► queued ──► running ──► succeeded
        │              │           │  └────► failed
        └──► failed    │           └──► queued      (requeue, up to 3 attempts)
   any non-terminal ───┴───────────────► cancelled
```

Every transition goes through `services/finetune_events.transition()`. It is
checked against `VALID_TRANSITIONS`, stamps `queued_at`, `started_at` or
`finished_at`, and writes an event.

## Limits serving imposes

| Constraint | Why | Enforced |
|---|---|---|
| `lora.rank ∈ {8, 16, 32, 64}` | Serving runs vLLM with `--max-lora-rank 64`. An adapter with a larger `r` doesn't just fail to load: **the whole server fails to start.** | 422 at create; artifact re-checked at upload |
| `target_modules` ⊆ `q,k,v,o,gate,up,down_proj`, or `"all-linear"` | `all-linear` on Qwen2 dense resolves to exactly these 7 and serves. `lm_head`, `embed_tokens` and `modules_to_save` were not tested. | 422 at create; artifact re-checked at upload |
| Base model pinned on the job (`base_source_ref` + `base_source_revision`) | vLLM never checks an adapter's base. A shape-identical wrong base loads silently and returns garbage with HTTP 200. | Snapshotted at create; the adapter's `base_model_name_or_path` must match at upload |

The base model's `base_model_name_or_path` is free text with no revision, so a
match is necessary but not sufficient. **The job's pinned revision is the
identity serving must load.** The catalogue stores it as a commit SHA,
and the API refuses to finetune a base whose revision is not a SHA.

**A base is trainable only if its catalogue entry has a `chat_template`**
(LLaMA-Factory's name for the template the base was trained with, e.g.
`qwen`). A wrong template trains without error and serves garbage, so it is
curated, never guessed. The API refuses a job on a base without one (400,
naming the bases that are trainable), and the runner trains with the value
from the poll payload, so there is one list.

## Tables

All three are new tables; `batches` gets no new columns. `create_all()` gives
everyone a new table for free, but it can never add a column.

### `finetune_jobs`

Who and what: `user_id`, `api_key_id`, `org_id`. `org_id` is the org the
caller named in `organization_id` (they must be a member, or the request is a
403) or, when they named none, their only org. A caller in several orgs, or in
none, who names none gets a 400. Only that org's workers are offered the job,
so its dataset never reaches another provider's runner. The pinned base: `base_model_id`,
`base_source_ref`, `base_source_revision`. Inputs: `training_file_id`,
`validation_file_id`. Then `method`, `suffix`, `seed`. Hyperparameters:
`n_epochs`, `batch_size`, `learning_rate`, `max_seq_length`. LoRA:
`lora_rank`, `lora_alpha`, `lora_dropout`, `target_modules`. State: `status`,
`error` (JSON `{code, param, message, details?}`), `attempts`. Results:
`training_file_stats` (validator output), `trained_tokens`, `fine_tuned_model`
(the serving name, `ft:<base>:<suffix>:<id>`). Timestamps.

### `finetune_events`

An append-only log of `level` (info, warn, error), `type` (message, metrics),
`message` and `data` (JSON). Progress lives here, not in columns: a loss curve
is a series. The runner's source is LLaMA-Factory's `trainer_log.jsonl`, one
JSON object per log step, and each line becomes one `metrics` event. The
integer id is the pagination cursor (`ftevent-<n>`).

### `finetune_artifacts`: the fields serving needs

| Field | Source | Why serving needs it |
|---|---|---|
| `file_id`, `sha256`, `bytes` | backend | Locate the adapter and verify it is the one validated |
| `base_model_id`, `base_source_ref`, `base_source_revision` | job | Load exactly this base; vLLM won't check |
| `peft_type` | `adapter_config.json` | Must be `LORA` |
| `lora_rank` (`r`) | `adapter_config.json` | Must be ≤ the server's `--max-lora-rank` |
| `lora_alpha` | `adapter_config.json` | Scaling; recorded for reproduction |
| `target_modules` (resolved list) | `adapter_config.json` | Must be the proven-servable set |
| `modules_to_save` | `adapter_config.json` | Must be empty to serve as a plain LoRA |
| `engine`, `engine_version`, `engine_image` | worker (self-reported) | Reproduction; the pinned engine stack |
| `metrics` | worker | Final train/eval loss |
| `servable`, `unservable_reasons` | backend | The verdict, from `adapter_unservable_reasons()` |
| `kind`, `step` | worker | `adapter` now; `checkpoint` rows are where resume will come from |
| `catalog_entry_id` | later | Set when the adapter is registered as a catalogue entry under its base. Registration is a write to this column, not a schema change. |

The backend reads everything adapter-related **from the uploaded zip's
`adapter_config.json`**, not from the worker's report. If the adapter is not
servable, the artifact row is still kept for inspection, but the job ends
`failed` with `error.code = "unservable_adapter"`.

The runner must also chmod adapter files readable before zipping. Engines
write `adapter_model.safetensors` as `0600`.

## Dataset validator

The format is chat JSONL, one object per line, UTF-8 (a BOM is tolerated):
`{"messages": [{"role": "system"|"user"|"assistant", "content": "…"}, …]}`.
A system turn may only come first. The last turn must be `assistant`. A file
needs at least 10 examples and at most 50,000, and 100 MB.

**Output**, stored in `training_file_stats` and in a validation event:

- `n_examples`
- `total_tokens`
- `min`, `p50`, `p95`, `max`
- `n_truncated`: examples over `max_seq_length`. These produce a `warn`
  event, not a failure.
- a length `histogram` with bucket edges at 128, 256, 512, … 8192, and then
  everything above 8192.

Tokens are counted with the base model's own tokenizer, fetched from the HF hub
via `tokenizers`, plus 5 template tokens per turn. If the hub is unreachable,
it falls back to a chars/4 estimate. `token_count_method` records which method
was used, so an estimate is never mistaken for an exact count.

**Every error says how to fix it.** Each error is
`{line, code, field, message, hint}`. The common wrong formats are recognised
by name, each with a conversion hint:

- prompt/completion
- Alpaca instruction/output
- ShareGPT conversations with from/value
- a JSON array instead of JSONL
- a pretty-printed multi-line record
- role typos such as `human` or `gpt`

The job's `error.message` is the first problem plus its fix, for example:
`line 1: prompt/completion pairs are not supported — fix: convert each line to
{"messages": …} (and 11 more)`.

## Runner protocol (`/workers/finetune-*`, worker `gk-` key)

The runner is forge-runner ([`runner/`](https://github.com/gamekeepers/sheshnag/blob/develop/runner/README.md)), a separate
process from the batch daemon. It registers and heartbeats like any worker
(`/workers/register`, `/workers/{id}/heartbeat`), including while it
supervises a run.

1. `POST /workers/finetune-poll`: claims the oldest `queued` job of the
   worker's org whose training VRAM fits the worker's **free** VRAM (from its
   last heartbeat, where a worker that has reported none fits nothing and one
   that has reported nothing yet fits anything), moves it to `running`, and
   returns the hyperparameters,
   the pinned base, its `chat_template`, `dataset_path`, `engine` and
   `engine_image`. The runner runs the `engine_image` it is sent, so the
   backend's pin is the one used. A runner polls only between jobs, so a poll
   from a worker that still holds a `running` job settles that job first (see
   below).
2. `GET <dataset_path>`: workers may read files belonging to a job assigned to
   their org. A file shared by several jobs (a hyperparameter rerun) is
   readable by every org that has one of those jobs assigned.
3. `POST /workers/finetune-progress`: send one per trainer log step
   (`current_step`, `total_steps`, `current_epoch`, `loss`, `learning_rate`,
   `eval_loss`). The response's `stop: true` means the job has ended
   (cancelled, or failed past its time limit), so kill the engine. The
   worker heartbeat answers `stop` the same way for the `current_job_id` it
   names, every 30 s, so a run hung between logged steps is stopped too.
4. `POST /workers/finetune-upload-adapter`: multipart. Send the zip (containing
   `adapter_config.json` and `adapter_model.safetensors`) plus `engine`,
   `engine_version`, `engine_image`, and `metrics` (JSON).
5. `POST /workers/finetune-report-failure`: `error` (shown to the user),
   `code`, and `retryable`. A retryable failure requeues the job, which
   restarts from step 0, and the event log says so. It fails for good after 3
   attempts. A non-retryable failure (bad config, nothing to train on, base
   unavailable) fails at once. The runner reports failures outside the
   engine too: `engine_not_started` (e.g. no docker), `adapter_upload_failed`,
   and `runner_error` for anything unexpected, so one bad job never takes the
   runner down. A 409 on upload means the job was cancelled after training;
   the runner keeps the adapter on disk and reports nothing.

**Training is never restarted silently.** The worker sweep that requeues
batches leaves finetune jobs alone. If a running job's runner stops
heartbeating for 10 minutes, the job is **failed** with `runner_lost` and a
message telling the user to resubmit. It is never requeued from step 0
without their knowledge. Neither message names the provider's machine.

### Limits on use

The GPU is shared and a job holds it for hours, so how much one user or org
can run is capped. The constants are in `finetune_contract.py`.

| Limit | Value | When it bites |
| --- | --- | --- |
| Unfinished jobs per user (`validating_files`, `queued`, `running`) | 2 | create answers **429** `limit: you already have …`; finishing or cancelling a job frees a slot |
| Unfinished jobs per org, across its members | 4 | create answers **429** `limit: organization '…' already has …` |
| Training time of one run | 8 hours from `started_at` | the sweeper **fails** the job with `time_limit_exceeded`; the runner's next heartbeat or progress report is answered `{"stop": true}`, as for a cancel, and it stops the engine |

A job is offered only to runners of the org it was submitted under
(`finetune_jobs.org_id`), so its dataset never reaches another org's machine.

A runner that restarts keeps its worker id (registration matches on hostname)
and heartbeats again at once, so its next poll settles the job it held:

| The held job | Outcome |
| --- | --- |
| `running`, no training step logged | requeued, spending an attempt; nothing was trained |
| `running`, a step logged | **failed** with `runner_restarted`; the user resubmits |
| already `cancelled` or finished | the assignment is dropped |

## Outside this contract

- **DPO and ORPO.** The engine supports them (`stage: dpo`,
  `pref_loss: sigmoid|orpo|simpo`). Adding them means a new `method.type` and
  a preference-pair validator, not new tables.
- **Resume from checkpoint.** A retry restarts from step 0. `kind='checkpoint'`
  artifacts carry the resume point.
- **The adapter does not record its base revision.** PEFT writes
  `"revision": null` into `adapter_config.json`. The job's pinned revision is
  the only record of it.
- **Registering the adapter in the catalogue.** Until an adapter has a
  catalogue entry, it cannot be named in `POST /v1/batches`; registration is
  one write to `catalog_entry_id`.

## Open items

- The backend needs outbound HF hub access for exact token counts. Without
  it, stats are estimates. Set `HF_TOKEN` for rate limits.
- Free VRAM is as fresh as the last heartbeat (30 s). The runner's
  `--min-free-vram-gb` check just before it polls is the second guard.

## Fixed rules

- Catalogue HF entries must be pinned to commit SHAs. The API refuses to
  finetune any base whose `source_revision` is not a 40-hex SHA.
- A base must be one the caller can see: a public catalogue entry, or one
  belonging to an organization they are a member of. A private entry answers
  as an id that names nothing, so holding one reveals neither its existence
  nor the source and revision it pins.
- A base is trainable only with a `chat_template` on its catalogue entry. It
  must be the template the base was trained with: a wrong one trains without
  error and serves garbage, so the API refuses a base without it, and the
  runner takes the template from the poll payload. The template is pinned on
  the job with the base, so editing the entry leaves a queued job alone.
- Training VRAM is estimated as 3.2× the catalogue's inference `vram_gb`,
  measured for bf16 LoRA at the contract defaults.
