"""Issue #132: the worker API key was on disk at the umask default until the
chmod that followed the write."""

import json
import os
import stat

import pytest

from daemon import registration
from daemon.registration import RegistrationManager

posix_only = pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def test_file_is_created_owner_only(tmp_path, monkeypatch):
    """The mode is part of the call that creates the file."""
    opened = []
    real_open = os.open

    def spy(path, flags, mode=0o777, **kwargs):
        opened.append((os.fspath(path), mode))
        return real_open(path, flags, mode, **kwargs)

    monkeypatch.setattr(registration.os, "open", spy)
    path = tmp_path / "credentials.json"
    RegistrationManager(str(path))._save_credentials("gk-secret", "w1")

    assert (str(path), 0o600) in opened
    assert json.loads(path.read_text()) == {"api_key": "gk-secret", "worker_id": "w1"}


@posix_only
@pytest.mark.parametrize("existing", [False, True])
def test_key_is_never_written_to_a_readable_file(tmp_path, monkeypatch, existing):
    path = tmp_path / "credentials.json"
    if existing:
        path.write_text("a longer file left behind by an older daemon")
        path.chmod(0o644)

    modes = []
    real_dump = json.dump

    def dump(data, f):
        modes.append(_mode(path))
        real_dump(data, f)

    monkeypatch.setattr(registration.json, "dump", dump)
    previous = os.umask(0o022)
    try:
        RegistrationManager(str(path))._save_credentials("gk-secret", "w1")
    finally:
        os.umask(previous)

    assert modes == [0o600]
    assert _mode(path) == 0o600
    assert json.loads(path.read_text())["api_key"] == "gk-secret"


def test_saving_again_replaces_the_previous_credentials(tmp_path):
    manager = RegistrationManager(str(tmp_path / "credentials.json"))
    manager._save_credentials("gk-a-much-longer-first-key", "worker-one")
    manager._save_credentials("gk-2", "w2")

    assert manager.load_saved_credentials() == "gk-2"
    assert manager.load_saved_worker_id() == "w2"
