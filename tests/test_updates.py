"""Update facts with a simulated transport: no network, no model, no write outside ``tmp_path``."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from orchestrator import updates
from orchestrator.engine import OrchestratorEngine
from orchestrator.updates import (
    AIDO_CODE_RELEASES,
    ENGINE_RELEASES,
    OLLAMA_RELEASES,
    ChangeEvidence,
    FrontendInfo,
    Subject,
    UpdateItem,
    UpdateStatus,
    check_updates,
    decide,
    parse_version,
)

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
ENDPOINT = "http://ollama.test:11434"
FRONTEND = FrontendInfo("aido-code", "0.2.16", ">=0.2.25,<0.3")
MANIFEST = b'{"schemaVersion":2,"layers":[]}'
DIGEST = hashlib.sha256(MANIFEST).hexdigest()
QWEN = "https://registry.ollama.ai/v2/library/qwen/manifests/4b"


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("AIDO_UPDATE_CHECK", raising=False)
    monkeypatch.setenv("CODEX_OSS_BASE_URL", f"{ENDPOINT}/v1")
    monkeypatch.setattr(updates, "_engine_version", lambda: "0.2.25")


def _release(tag: str) -> bytes:
    return json.dumps({"tag_name": tag}).encode()


def _tags(**models: str) -> bytes:
    return json.dumps({"models": [{"name": n.replace("__", ":"), "digest": d} for n, d in models.items()]}).encode()


class Transport:
    def __init__(self, **overrides: object) -> None:
        self.calls: list[str] = []
        self.answers: dict[str, object] = {
            AIDO_CODE_RELEASES: _release("v0.2.17"),
            ENGINE_RELEASES: _release("v0.2.25"),
            OLLAMA_RELEASES: _release("v0.41.0"),
            f"{ENDPOINT}/api/version": json.dumps({"version": "0.40.0"}).encode(),
            f"{ENDPOINT}/api/tags": _tags(qwen__4b=DIGEST),
            f"{ENDPOINT}/api/ps": b'{"models": []}',
            QWEN: MANIFEST,
        }
        self.answers.update(overrides)

    async def __call__(self, url: str, timeout: float) -> tuple[int, bytes]:
        self.calls.append(url)
        answer = self.answers[url]
        if isinstance(answer, float):
            await asyncio.sleep(answer)
            answer = b"{}"
        if isinstance(answer, BaseException):
            raise answer
        if isinstance(answer, int):
            raise urllib.error.HTTPError(url, answer, "refused", None, None)
        return 200, answer  # type: ignore[return-value]


def _check(tmp_path: Path, transport: Transport, *, now: datetime = NOW, frontend=FRONTEND):
    return check_updates(frontend, http_get=transport, clock=lambda: now, cache_path=tmp_path / "updates.json")


def _by_name(report) -> dict[str, UpdateItem]:
    return {item.name: item for item in report.items}


def test_every_subject_with_its_source(tmp_path):
    items = _by_name(_check(tmp_path, Transport()))

    assert {n: i.status for n, i in items.items()} == {
        "aido-code": UpdateStatus.UPDATE_AVAILABLE,
        "ai-dev-orchestrator": UpdateStatus.UP_TO_DATE,
        "ollama": UpdateStatus.UPDATE_AVAILABLE,
        "qwen:4b": UpdateStatus.UP_TO_DATE,
    }
    assert items["aido-code"].latest == "0.2.17" and items["aido-code"].source_url == AIDO_CODE_RELEASES
    assert items["qwen:4b"].source_url == QWEN and items["qwen:4b"].installed == DIGEST[:12]
    assert all(i.observed_at == NOW and not i.from_cache for i in items.values())


def test_engine_outside_the_frontend_range_is_incompatible(tmp_path):
    item = _by_name(_check(tmp_path, Transport(**{ENGINE_RELEASES: _release("v0.3.0")})))["ai-dev-orchestrator"]
    assert item.status is UpdateStatus.INCOMPATIBLE and ">=0.2.25,<0.3" in item.detail


def test_a_differing_digest_is_a_change_never_an_update(tmp_path):
    item = _by_name(_check(tmp_path, Transport(**{QWEN: MANIFEST + b" "})))["qwen:4b"]
    assert item.status is UpdateStatus.UNKNOWN and item.change is ChangeEvidence.DIGEST_DIFFERS


@pytest.mark.parametrize(("answer", "detail"), [
    (OSError("no route"), "offline"), (TimeoutError(), "timeout"), (403, "http 403"), (429, "http 429"),
    (404, "no published release"), (b"not json", "invalid response"), (b"{}", "invalid response"),
    (_release("nightly"), "unparseable version"), (b"x" * 1_048_577, "response too large"),
])
def test_an_unusable_source_is_unknown_with_its_reason(tmp_path, answer, detail):
    items = _by_name(_check(tmp_path, Transport(**{AIDO_CODE_RELEASES: answer})))
    assert items["aido-code"].status is UpdateStatus.UNKNOWN
    assert items["aido-code"].detail == detail
    assert items["ai-dev-orchestrator"].status is UpdateStatus.UP_TO_DATE


def test_offline_ollama_and_absent_or_foreign_models(tmp_path):
    offline = _by_name(_check(tmp_path, Transport(**{
        f"{ENDPOINT}/api/version": OSError(), f"{ENDPOINT}/api/tags": OSError(), f"{ENDPOINT}/api/ps": OSError(),
    })))
    assert offline["ollama"].status is UpdateStatus.UNKNOWN and offline["ollama"].detail == "local Ollama: offline"
    assert not any(i.subject is Subject.LOCAL_MODEL for i in offline.values())

    transport = Transport(**{
        f"{ENDPOINT}/api/tags": json.dumps({"models": [
            {"name": "qwen:4b", "digest": DIGEST},
            {"name": "hf.co/org/model:latest", "digest": DIGEST},
            {"name": "big:cloud", "digest": DIGEST},
        ]}).encode(),
        QWEN: 404,
    })
    items = _by_name(_check(tmp_path / "other", transport))
    assert items["qwen:4b"].detail == "not in the Ollama registry"
    for name in ("hf.co/org/model:latest", "big:cloud"):
        assert items[name].status is UpdateStatus.UNKNOWN and items[name].source_url is None
    assert [u for u in transport.calls if "registry" in u] == [QWEN]


def test_nothing_but_read_requests(tmp_path):
    transport = Transport()
    _check(tmp_path, transport)
    assert not any(word in url for url in transport.calls for word in ("generate", "chat", "pull", "load"))


def test_remote_facts_are_cached_for_a_day_and_statuses_follow_the_installed_version(tmp_path, monkeypatch):
    _check(tmp_path, Transport())
    cached = Transport()
    monkeypatch.setattr(updates, "_engine_version", lambda: "0.2.24")

    items = _by_name(_check(tmp_path, cached, now=NOW + timedelta(hours=23)))

    assert all(url.startswith(ENDPOINT) for url in cached.calls)
    assert items["ai-dev-orchestrator"].status is UpdateStatus.UPDATE_AVAILABLE
    assert items["ai-dev-orchestrator"].from_cache and items["ai-dev-orchestrator"].observed_at == NOW

    expired = Transport()
    _check(tmp_path, expired, now=NOW + timedelta(hours=25))
    assert ENGINE_RELEASES in expired.calls and QWEN in expired.calls


@pytest.mark.parametrize("content", ["{not json", '{"schema": 99, "entries": {}}', '{"schema": 1, "entries": []}', ""])
def test_a_corrupt_or_unknown_cache_is_ignored(tmp_path, content):
    (tmp_path / "updates.json").write_text(content)
    assert _by_name(_check(tmp_path, Transport()))["aido-code"].latest == "0.2.17"


def test_failures_are_not_cached(tmp_path):
    _check(tmp_path, Transport(**{AIDO_CODE_RELEASES: OSError()}))
    assert _by_name(_check(tmp_path, Transport()))["aido-code"].status is UpdateStatus.UPDATE_AVAILABLE


@pytest.mark.parametrize("opt_out", ["variable", "config", "unreadable config"])
def test_opt_out_contacts_nothing(tmp_path, monkeypatch, opt_out):
    if opt_out == "variable":
        monkeypatch.setenv("AIDO_UPDATE_CHECK", "0")
    else:
        path = tmp_path / "config" / "ai-dev-orchestrator" / "config.yaml"
        path.parent.mkdir(parents=True)
        path.write_text("check_updates: false\n" if opt_out == "config" else "check_updates: [")
    transport = Transport()

    report = _check(tmp_path, transport)

    assert not report.enabled and report.items == () and transport.calls == []
    assert not (tmp_path / "updates.json").exists()


def test_a_slow_source_is_bounded_and_does_not_hide_the_others(tmp_path, monkeypatch):
    monkeypatch.setattr(updates, "REQUEST_TIMEOUT_SECONDS", 0.2)
    started = time.monotonic()

    items = _by_name(_check(tmp_path, Transport(**{AIDO_CODE_RELEASES: 30.0})))

    assert time.monotonic() - started < 3
    assert items["aido-code"].detail == "timeout"
    assert items["ai-dev-orchestrator"].status is UpdateStatus.UP_TO_DATE


def test_public_facade_needs_no_project_and_never_raises(tmp_path, monkeypatch):
    async def broken(url: str, timeout: float):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(updates, "_default_http_get", broken)
    monkeypatch.setattr(updates, "default_cache_path", lambda: tmp_path / "updates.json")

    report = OrchestratorEngine.check_updates()

    assert report.enabled
    assert {i.status for i in report.items} == {UpdateStatus.UNKNOWN}
    assert {i.subject for i in report.items} == {Subject.ENGINE, Subject.OLLAMA_RUNTIME}


@pytest.mark.parametrize(("installed", "latest", "expected"), [
    ("1.2.0", "1.2", UpdateStatus.UP_TO_DATE), ("1.3", "1.2", UpdateStatus.UP_TO_DATE),
    ("1.2.9", "1.2.10", UpdateStatus.UPDATE_AVAILABLE), ("1.0rc1", "1.0", UpdateStatus.UPDATE_AVAILABLE),
    ("1.0", "1.1rc1", UpdateStatus.UPDATE_AVAILABLE), ("1.0.dev1", "1.0a1", UpdateStatus.UPDATE_AVAILABLE),
    ("1.0", "1.0.post1", UpdateStatus.UPDATE_AVAILABLE), ("1.0", None, UpdateStatus.UNKNOWN),
    (None, "1.0", UpdateStatus.UNKNOWN), ("1.0", "latest", UpdateStatus.UNKNOWN),
])
def test_version_decision(installed, latest, expected):
    assert decide(installed, latest)[0] is expected


@pytest.mark.parametrize("specifier", [None, "", "~=1.0", "1.0", ">=x"])
def test_a_range_that_cannot_be_read_never_means_incompatible(specifier):
    assert decide("1.0", "2.0", specifier)[0] is UpdateStatus.UPDATE_AVAILABLE


def test_contract_rejects_claims_without_evidence():
    fields = dict(
        subject=Subject.ENGINE, name="e", installed="1", latest=None, change=ChangeEvidence.NONE,
        source_url=None, observed_at=NOW,
    )
    with pytest.raises(ValueError):
        UpdateItem(status=UpdateStatus.UPDATE_AVAILABLE, **fields)
    with pytest.raises(ValueError):
        UpdateItem(status=UpdateStatus.UNKNOWN, **{**fields, "observed_at": datetime(2026, 1, 1)})
    assert parse_version("v0.40.21") > parse_version("0.40.3")
