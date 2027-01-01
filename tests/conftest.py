import pytest

from orchestrator import worker_health


@pytest.fixture(autouse=True)
def runtime_worker_health_db(tmp_path, monkeypatch):
    db_path = tmp_path / "worker_health.sqlite"
    monkeypatch.setattr(worker_health, "_default_db_path", lambda: db_path)
    return db_path


@pytest.fixture(scope="session", autouse=True)
def isolated_git_config(tmp_path_factory: pytest.TempPathFactory):
    global_config = tmp_path_factory.mktemp("git-config") / "config"
    global_config.touch()
    with pytest.MonkeyPatch.context() as environment:
        environment.setenv("GIT_CONFIG_GLOBAL", str(global_config))
        environment.setenv("GIT_CONFIG_NOSYSTEM", "1")
        # A governed pytest run can inherit the worker's commit identity.
        for key in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
            environment.delenv(key, raising=False)
        yield
