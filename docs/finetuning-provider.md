# Lend a GPU for finetuning

**Who this is for:** you run a Linux machine with an NVIDIA GPU, and the people
running a Sheshnag deployment have asked you to train their users' finetuning
jobs on it. If you want to *submit* a job instead, read
[Finetune a model](finetuning.md).

*Verified against code: 2026-12-09.*

Finetuning is not done by the batch daemon from [Lend your GPU](provider.md).
A training run holds the GPU for hours, so it has its own runner,
**forge-runner**, which you install next to the daemon or instead of it. On a
machine that runs both, [give the runner its own name](#sharing-a-machine-with-the-batch-daemon)
before you start it for the first time.

---

## What you are agreeing to

forge-runner asks the control plane every 10 seconds whether a finetuning job
is waiting for **your organisation**. When one is, it downloads the job's
dataset, trains a LoRA adapter with the pinned LLaMA-Factory image under
Docker, streams progress back, uploads the adapter, and waits again.

**What it occupies while a job runs**

| Resource | How much |
|---|---|
| GPU | The whole run, from minutes up to the 8-hour training limit. A run past it is stopped at the runner's next heartbeat and fails with `time_limit_exceeded`. The container sees every NVIDIA GPU on the machine (`--device nvidia.com/gpu=all`). |
| VRAM | Roughly 3.2 × the base model's inference size: about 4.8 GB for Qwen2.5-0.5B. |
| RAM and CPU | Up to 32 GB and 12 CPUs per run, plus 4 GB of shared memory (Docker limits). |
| Disk | The work directory keeps each job's dataset, logs and adapter zip; the Hugging Face cache keeps every base model trained on. Clear old job directories yourself. |
| Network | Outbound only: the dataset comes down from the control plane and the adapter goes up. The base model is downloaded on first use unless you cache it first. |

**What it does not do**

- It runs **one job at a time**, and claims a job only while the GPU has at
  least `--min-free-vram-gb` free (4.5 GB by default). The control plane also
  fits each job against the free VRAM your runner last reported, so a job too
  big for what's free stays queued instead of crowding out other work on the
  card.
- It only receives jobs submitted under **your organisation**. Another
  organisation's datasets never reach your machine.
- It never accepts inbound connections, and it runs no command the operator
  chooses: only the pinned training image, with the generated config.
- It runs as your user, not root. `docker` must work for that user without
  sudo. Rootless Docker does that with no group. Otherwise the user must be
  in the `docker` group, which on most machines is root-equivalent: use an
  account meant for it.

---

## Before you start

| You need | Notes |
|---|---|
| **Linux with an NVIDIA GPU** | The runner reads the GPU through `nvidia-smi`. Other vendors are not supported for training. |
| **Docker and the NVIDIA Container Toolkit, with CDI** | Runs use `--device nvidia.com/gpu=all`, which needs the CDI spec: `sudo nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml`. `docker info` must work as your user: rootless Docker, or membership of the `docker` group. |
| **Python 3.10+** | For the runner itself; training happens inside the image. |
| **The platform URL** | From whoever runs the deployment. |
| **A worker key** (`gk-…`) | From the Provider portal's **Worker keys**, in the organisation whose jobs you will train. See [Get your worker key](provider.md#1-get-your-worker-key). |

---

## Install

```bash
git clone https://github.com/gamekeepers/sheshnag.git
python3 -m venv ~/venvs/forge-runner
~/venvs/forge-runner/bin/pip install ./sheshnag/runner

# Settings. Created 0600 before the worker key is written into it.
mkdir -p ~/.forge-runner
install -m 600 /dev/null ~/.forge-runner/env
cat >> ~/.forge-runner/env <<'EOF'
FORGE_BACKEND_URL=https://sheshnag.example.edu
FORGE_API_KEY=gk-...
HF_HOME=/srv/forge/hf-cache
EOF
```

**Before the first job, warm the caches.** A job that starts with a
multi-gigabyte download spends its time on the network, not the GPU:

- Pull the training image by the digest the deployment pins. It is
  `ENGINE_IMAGE` in `backend/finetune_contract.py`, and the
  [Finetuning contract](reference/finetune-contract.md) names the engine
  version.
- Download each base model on the deployment's menu into `HF_HOME`, at the
  revision its catalogue entry pins, with `huggingface-cli download` from the
  `huggingface_hub` package:
  `HF_HOME=/srv/forge/hf-cache huggingface-cli download Qwen/Qwen2.5-0.5B-Instruct --revision 7ae557604adf67be50417f59c2c2f167def9a775`.
- A **gated** base model must be in the cache before its first job: the
  training container reads the cache and is given no Hugging Face token.
  Accept the model's licence on huggingface.co, then add your token to that
  one download: `HF_TOKEN=hf_… HF_HOME=/srv/forge/hf-cache huggingface-cli
  download <repo> --revision <pinned revision>`.

### Run it as a service

A job submitted on the site is picked up only while the runner is running.
Run it as a systemd user unit, like the other Sheshnag services. The unit is
`scripts/forge-runner.service` in the repository:

```bash
mkdir -p ~/.config/systemd/user
cp sheshnag/scripts/forge-runner.service ~/.config/systemd/user/
```

If the batch daemon runs on this machine too, edit the unit as described in
[Sharing a machine with the batch daemon](#sharing-a-machine-with-the-batch-daemon)
before you go on. Then start it:

```bash
systemctl --user daemon-reload
systemctl --user enable --now forge-runner
loginctl enable-linger "$USER"      # keep it running with nobody logged in
```

### Sharing a machine with the batch daemon

The control plane knows a worker by its organisation and hostname, and the
batch daemon registers under the machine's hostname. If both run on this
machine for the same organisation, give the runner its own name, or the two
share one worker record and each registration replaces the other's runtimes
and models. Add `--hostname` to `ExecStart` in
`~/.config/systemd/user/forge-runner.service` (systemd expands `%H` to the
machine's hostname):

```ini
ExecStart=%h/venvs/forge-runner/bin/forge-runner serve --work-dir %h/forge-runner/jobs --hostname %H-forge
```

Do this before the runner's first start. If it has already started under the
machine's hostname, the batch daemon's runtimes are gone from its worker
record, and only a registration puts them back. After editing the unit,
restart the runner first, then the daemon:

```bash
systemctl --user daemon-reload
systemctl --user restart forge-runner
systemctl --user restart gpu-daemon
```

### Check it worked

```bash
journalctl --user -u forge-runner -f
```

You should see `Registered as worker …; polling https://…`. When the GPU is
busy with other work you'll see `Only N GB VRAM free (< 4.5); not claiming a
job`, and the runner tries again on the next poll.

If `systemctl --user status forge-runner` shows `failed` with exit status 2,
the env file has no `FORGE_API_KEY`. The unit does not retry a configuration
error; fix the file and `systemctl --user restart forge-runner`.

---

## Everyday operations

| You want to | Do this |
|---|---|
| See what it is doing | `journalctl --user -u forge-runner -f` |
| Stop lending for a while | `systemctl --user stop forge-runner`. A running job's container is stopped and the job is reported `runner_stopped`; it goes back in the queue for the next free runner, and fails only once its attempts run out. |
| Start again | `systemctl --user start forge-runner`. On start it stops any training container a previous run of the runner left behind. |
| Leave room on a shared card | Raise `--min-free-vram-gb`: add it to `ExecStart` in the unit, then `systemctl --user daemon-reload` and restart. |
| Free disk | Delete old job directories under `~/forge-runner/jobs/`. A job's adapter zip stays there after upload. |

A runner that goes quiet for 10 minutes mid-job fails that job with
`runner_lost`. A runner that restarts mid-job fails it with
`runner_restarted`, unless no training step had been logged yet, in which
case the job is requeued. The user sees a reason, never your machine's name.

## When a job fails on your machine

The runner reports a `code` with every failure. Ones that point at the
worker, not the user's job:

| code | Usually means |
|---|---|
| `gpu_out_of_memory` | Something else took VRAM after the job was claimed. Raise `--min-free-vram-gb`. |
| `engine_not_started` | Docker is missing or not running, `docker` doesn't work for your user, or the CDI spec is missing. |
| `worker_disk_full` | The work directory or the HF cache filled the disk. |
| `network_error` | The connection dropped while the base model was downloading. Warm the HF cache. |
| `base_model_unavailable` | Hugging Face refused the base model: the repository is gated, or gone. Download a gated one into the cache with your token (see [Install](#install)); for a missing one, ask the deployment's admin. |
| `runner_error` | A bug in forge-runner. The runner keeps serving; report it with the log. |

The full list, with what the user sees, is in
[Finetune a model](finetuning.md#when-it-fails).

## Stop lending

```bash
systemctl --user disable --now forge-runner
rm ~/.config/systemd/user/forge-runner.service
rm -r ~/.forge-runner ~/venvs/forge-runner
```

Then revoke the worker key in the Provider portal. The work directory and the
HF cache are yours to delete or keep.
