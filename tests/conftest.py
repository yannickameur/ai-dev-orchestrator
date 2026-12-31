from functools import partial

import pytest

from orchestrator import project_runtime
from orchestrator.worker_health import WorkerHealth


@pytest.fixture(autouse=True)
def runtime_worker_health_db(tmp_path, monkeypatch):
    db_path = tmp_path / "worker_health.sqlite"
    monkeypatch.setattr(project_runtime, "WorkerHealth", partial(WorkerHealth, db_path))
    return db_path
