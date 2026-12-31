import pytest

from orchestrator import worker_health


@pytest.fixture(autouse=True)
def runtime_worker_health_db(tmp_path, monkeypatch):
    db_path = tmp_path / "worker_health.sqlite"
    monkeypatch.setattr(worker_health, "_default_db_path", lambda: db_path)
    return db_path
