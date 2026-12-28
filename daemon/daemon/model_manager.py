import logging
import time
from typing import Optional, Set

from daemon.executors.base import BaseExecutor
from daemon.client import BackendClient

logger = logging.getLogger(__name__)

# A pull streams an event per chunk — thousands for a large model — and each
# report is an HTTP round trip that the pull waits for.
DOWNLOAD_REPORT_INTERVAL_SECONDS = 2.0
DOWNLOAD_REPORT_PERCENT_STEP = 5.0


class _DownloadThrottle:
    """Decides which events of one pull are worth reporting."""

    def __init__(self):
        self._status: Optional[str] = None
        self._percent = 0.0
        self._reported_at = 0.0

    def should_report(self, status: str, completed: int, total: int) -> bool:
        """True for a new status, enough progress, or enough elapsed time.

        Ollama names the layer in the status, so the first event of every
        layer is reported, and so is the final "success".
        """
        now = time.monotonic()
        percent = 100.0 * completed / total if total else 0.0
        if (
            status == self._status
            and abs(percent - self._percent) < DOWNLOAD_REPORT_PERCENT_STEP
            and now - self._reported_at < DOWNLOAD_REPORT_INTERVAL_SECONDS
        ):
            return False
        self._status = status
        self._percent = percent
        self._reported_at = now
        return True


class ModelManager:
    """
    Manages model availability and downloads for any runtime.
    """
    
    def __init__(self, executor: BaseExecutor, client: BackendClient, worker_id: str):
        self._executor = executor
        self._client = client
        self._worker_id = worker_id
        self._available_models: Set[str] = set()

    def update_worker_id(self, worker_id: str):
        """Adopt the backend-assigned worker id after registration.

        The constructor value is only the local placeholder — the
        control plane assigns the real id at register time, after this
        manager is built.
        """
        self._worker_id = worker_id

    
    async def refresh_models(self):
        """Refresh the list of locally available models."""
        models = await self._executor.list_models()
        self._available_models = set(models)
    
    async def ensure_model(self, model_name: str) -> bool:
        """
        Ensure a model is available locally. Download if needed.
        Reports download progress to the platform.
        """
        if model_name in self._available_models:
            return True
        
        # Check with the runtime directly
        await self.refresh_models()
        if model_name in self._available_models:
            return True
            
        logger.info(f"Model '{model_name}' not found locally — attempting to pull...")
        
        throttle = _DownloadThrottle()

        async def progress_callback(progress):
            status = progress.get("status", "downloading")
            completed = progress.get("completed", 0)
            total = progress.get("total", 0)
            if not throttle.should_report(status, completed, total):
                return
            await self._client.report_model_download(
                worker_id=self._worker_id,
                model_name=model_name,
                status=status,
                completed=completed,
                total=total,
            )
        
        success = await self._executor.pull_model(model_name, progress_callback)
        if not success:
            return False

        # Never trust the pull's return value alone — re-verify against
        # the runtime's own inventory (catches partial downloads and any
        # error mode the stream didn't surface).
        await self.refresh_models()
        return model_name in self._available_models
