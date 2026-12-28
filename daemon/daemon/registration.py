import asyncio
import os
import json
import logging
from pathlib import Path
from typing import List, Optional

from daemon.hardware import apply_declared_vram, detect_hardware
from daemon.models import WorkerInfo, WorkerRuntimeBundle

logger = logging.getLogger(__name__)

class RegistrationManager:
    """
    Handles worker registration with the control plane.

    The org worker API key (spec §8.0/§17) is an *input*: it is created
    in the dashboard and configured on the daemon (config/env/CLI).
    Registration authenticates with it and returns the backend-assigned
    worker_id, which is persisted locally alongside the key so restarts
    reuse the same worker identity.
    """

    def __init__(self, credentials_path: str):
        self._credentials_path = Path(credentials_path)
        self._credentials_path.parent.mkdir(parents=True, exist_ok=True)

    async def register(self, client, config, runtimes: List[WorkerRuntimeBundle]) -> str:
        """
        Register worker with the control plane, returning the assigned
        worker_id. Re-registering (same hostname + org) updates the
        worker's hardware/models on the backend.

        `runtimes` is one bundle per runtime this worker drives (models,
        digests, on-disk inventory scoped to that runtime). The backend
        creates one worker_runtimes row per bundle — a mixed worker
        advertises all of them in a single registration.
        """
        logger.info("Detecting hardware for registration...")
        hardware = await asyncio.to_thread(detect_hardware)
        # DAEMON_VRAM_GB must shape registration exactly as it shapes the
        # heartbeat, or the dashboard shows a GPU-less worker running GPU
        # batches (or a full-size GPU on a provider lending part of it).
        hardware["gpus"] = apply_declared_vram(
            hardware.get("gpus", []), config.vram_gb, name=config.gpu_name,
        )

        worker_info = WorkerInfo(
            worker_id=config.worker_id,
            hardware=hardware,
            runtimes=runtimes,
            status="online"
        )

        logger.info(f"Registering worker {config.worker_id}")
        result = await client.register_worker(worker_info)

        assigned_worker_id = result.get("worker_id", config.worker_id)
        self._save_credentials(config.api_key, assigned_worker_id)
        return assigned_worker_id

    def load_saved_credentials(self) -> Optional[str]:
        """Load API key from the credentials file."""
        if not self._credentials_path.exists():
            return None
        try:
            with open(self._credentials_path, "r") as f:
                data = json.load(f)
                return data.get("api_key")
        except Exception as e:
            logger.warning(f"Failed to read credentials file: {e}")
            return None

    def load_saved_worker_id(self) -> Optional[str]:
        """Load the backend-assigned worker id from the credentials file."""
        if not self._credentials_path.exists():
            return None
        try:
            with open(self._credentials_path, "r") as f:
                data = json.load(f)
                return data.get("worker_id")
        except Exception as e:
            logger.warning(f"Failed to read credentials file: {e}")
            return None

    def _save_credentials(self, api_key: str, worker_id: str):
        """Persist API key + assigned worker id to disk."""
        data = {
            "api_key": api_key,
            "worker_id": worker_id
        }
        try:
            # The key must never be readable by other local users, so the file
            # is created owner-only instead of being restricted afterwards.
            fd = os.open(
                self._credentials_path,
                os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                0o600,
            )
            with os.fdopen(fd, "w") as f:
                # The mode above is ignored for a file that already exists;
                # tighten one left behind by an older daemon before writing.
                if os.name == 'posix':
                    os.fchmod(f.fileno(), 0o600)
                json.dump(data, f)
        except Exception as e:
            logger.error(f"Failed to save credentials: {e}")
