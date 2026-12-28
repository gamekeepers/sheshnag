"""Issue #132: one POST per Ollama stream chunk while a model downloads."""

import pytest

from daemon import model_manager
from daemon.model_manager import ModelManager

LAYER = "pulling 8934d96d3f08"


class FakeClient:
    def __init__(self):
        self.reports = []

    async def report_model_download(self, **report):
        self.reports.append(report)


class FakeExecutor:
    """Replays a pull stream, `step` seconds of fake time per event."""

    def __init__(self, clock, events, step):
        self._clock, self._events, self._step = clock, events, step
        self._pulled = False

    async def list_models(self):
        return ["m:1b"] if self._pulled else []

    async def pull_model(self, _name, callback):
        for event in self._events:
            self._clock.now += self._step
            await callback(event)
        self._pulled = True
        return True


class Clock:
    now = 1000.0

    def monotonic(self):
        return self.now


async def _pull(monkeypatch, events, step):
    clock, client = Clock(), FakeClient()
    monkeypatch.setattr(model_manager, "time", clock)
    manager = ModelManager(FakeExecutor(clock, events, step), client, "w1")
    assert await manager.ensure_model("m:1b") is True
    return client.reports


def _layer(chunks):
    return [
        {"status": LAYER, "completed": i, "total": chunks} for i in range(1, chunks + 1)
    ]


@pytest.mark.asyncio
async def test_fast_pull_reports_progress_steps_not_chunks(monkeypatch):
    events = [
        {"status": "pulling manifest"}, *_layer(5000), {"status": "success"},
    ]
    reports = await _pull(monkeypatch, events, step=0.0001)

    # manifest + the layer's first event + one per 5 % + success
    assert len(reports) <= 23
    assert reports[0]["status"] == "pulling manifest"
    assert reports[-1]["status"] == "success"


@pytest.mark.asyncio
async def test_slow_pull_keeps_reporting_between_progress_steps(monkeypatch):
    """Reports double as liveness, so a slow download must not go quiet."""
    events = [{"status": LAYER, "completed": i, "total": 10**6} for i in range(100)]
    reports = await _pull(monkeypatch, events, step=0.5)

    assert len(reports) == 25  # 50 s of download, one report every 2 s


@pytest.mark.asyncio
async def test_final_status_is_reported_straight_after_another_report(monkeypatch):
    events = [
        {"status": LAYER, "completed": 100, "total": 100}, {"status": "success"},
    ]
    reports = await _pull(monkeypatch, events, step=0.0)

    assert [r["status"] for r in reports] == [LAYER, "success"]


@pytest.mark.asyncio
async def test_each_pull_starts_its_own_throttle(monkeypatch):
    clock, client = Clock(), FakeClient()
    monkeypatch.setattr(model_manager, "time", clock)
    for _ in range(2):
        executor = FakeExecutor(clock, [{"status": "success"}], 0.0)
        assert await ModelManager(executor, client, "w1").ensure_model("m:1b")

    assert len(client.reports) == 2
