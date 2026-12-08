# forge-runner

Turns a Sheshnag finetune job into a trained LoRA adapter. It polls
`/workers/finetune-poll` and writes a LLaMA-Factory config for the job. It then
runs the pinned engine image as a supervised subprocess, streams
`trainer_log.jsonl` back as progress events, and uploads the adapter.

It is deliberately **not** part of the batch daemon (`daemon/`). A six-hour
training run is not a batch of prompts. The backend never restarts a run from
step 0 behind the user's back: a lost runner fails its job with a reason, and
the user resubmits. The contract it implements is
[`docs/reference/finetune-contract.md`](../docs/reference/finetune-contract.md).

## Run it

```bash
python3 -m venv ~/venvs/forge-runner
~/venvs/forge-runner/bin/pip install -e runner/

# Against Sheshnag (worker gk- key from the dashboard):
FORGE_API_KEY=gk-... forge-runner serve \
    --backend-url https://sheshnag.example.org \
    --work-dir /data/forge/jobs --hf-cache /data/hf-cache

# One job, no backend: develop locally, run here
forge-runner run-local --job job.json --train train.jsonl [--validation test.jsonl] \
    --work-dir /data/forge/jobs --hf-cache /data/hf-cache
```

`job.json` takes the `/workers/finetune-poll` payload shape: `job_id`,
`source_ref`, `source_revision`, `chat_template`, `lora_rank`, `epochs`, and so on.

`serve` claims a job only when the GPU has at least `--min-free-vram-gb` free
(default 4.5). On a shared GPU, a job claimed into an OOM wastes an
attempt.

`--engine-cmd "llamafactory-cli train {config}"` runs a locally installed
engine instead of the docker image.

### As a service

A job submitted on the site is only picked up while `serve` is running, so on
a worker it runs as a systemd user unit,
[`scripts/forge-runner.service`](../scripts/forge-runner.service), like the
other Sheshnag services:

```bash
mkdir -p ~/.forge-runner ~/.config/systemd/user
install -m 600 /dev/null ~/.forge-runner/env   # 0600 before the key goes in
cat >> ~/.forge-runner/env <<'EOF'
FORGE_BACKEND_URL=https://sheshnag.example.org
FORGE_API_KEY=gk-...
HF_HOME=/srv/forge/hf-cache
EOF
cp scripts/forge-runner.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now forge-runner
loginctl enable-linger "$USER"     # keep running with nobody logged in
journalctl --user -u forge-runner -f
```

`docker` must work for the user without sudo: rootless Docker (its `rootless`
context needs no group), or membership of the `docker` group. Check with
`docker info` as that user before enabling the unit. Pull the engine image by the digest
the backend pins before the first job, and pre-cache every base model on the
deployment's menu under `HF_HOME`, so a job does not start with a download.
`systemctl --user stop forge-runner` stops a running job's container and
reports it `runner_stopped`. If the env file has no `FORGE_API_KEY`, the unit
stays `failed` (exit 2) and does not restart; fix the file and
`systemctl --user restart forge-runner`.

## What it does with a job

1. Downloads the training (and validation) file into `<work-dir>/<job_id>/data/`
   and converts it to LLaMA-Factory's sharegpt layout (`forge_runner/dataset.py`):
   OpenAI tool calls become `function_call` turns with parsed arguments, and
   parallel tool results are merged into one `tool` turn.
2. Writes `train.yaml` and `dataset_info.json`. The keys are listed in
   `forge_runner/config.py`. The chat template comes from the poll payload
   (the base's catalogue entry); a job without one is refused rather than
   guessed. For `run-local`, put `chat_template` in `job.json`.
3. Runs the LLaMA-Factory image the backend pinned in the payload's
   `engine_image` (`--image` only covers `run-local`; `docker run --rm --name forge-<job_id>`)
   with the job directory mounted at the same path inside the container.
4. Every 2 s it forwards new `trainer_log.jsonl` lines to
   `/workers/finetune-progress`, and heartbeats every 30 s. If the backend
   answers `stop: true`, it runs `docker stop`.
5. On exit 0, it zips `adapter_config.json` and `adapter_model.safetensors`
   (made 0644) and uploads them with the engine pin and `all_results.json`
   metrics.
6. Otherwise it classifies the engine log (`forge_runner/errors.py`) into a
   `code`, a message the user can act on, and `retryable`.

| code | retryable | typical cause |
|---|---|---|
| `gpu_out_of_memory` | yes | shared GPU had too little free VRAM |
| `runner_config_rejected` | no | the engine rejected a generated key (a runner bug) |
| `invalid_dataset` | no | a line could not be converted, or the file is not UTF-8 (only possible with `run-local`, which skips the backend's validator); the error names the training or validation file |
| `no_trainable_examples` | no | nothing survived the chat template / cutoff |
| `base_revision_missing`, `base_model_unavailable` | no | catalogue pin or HF access |
| `network_error`, `worker_disk_full`, `engine_not_started`, `engine_killed` | yes | the worker, not the job |
| `adapter_upload_failed` | yes | trained, but the upload failed; the zip stays in the job dir |
| `runner_error` | yes | an unexpected error in forge-runner itself; the runner keeps serving |
| `runner_stopped` | yes | the runner was stopped (SIGTERM, `systemctl stop`) during the run |
| `training_failed` | yes | anything else; the message quotes the engine's last error line |

## Tests

```bash
cd runner && pip install -e ".[dev]" && python -m pytest tests/ -q
```

`tests/fake_engine.py` stands in for `llamafactory-cli`. It writes a real
`trainer_log.jsonl` and adapter files, or fails the way the engine does, so
the supervisor is tested end to end without a GPU.
