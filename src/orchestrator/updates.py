"""Which updates exist for AIDO Code, the engine, Ollama and its models.

Read-only facts with their source (see ``docs/UPDATES_CYCLE.md``): nothing is
ever downloaded, installed, loaded or asked to a model, and no error reaches
the caller. A frontend only presents the report.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import tempfile
import urllib.error
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from importlib.metadata import PackageNotFoundError, version as installed_version
from pathlib import Path
from typing import Callable

import yaml

from orchestrator.providers.ollama_adapter import HttpGet, OllamaAdapter, _default_http_get, normalize_model_name

Clock = Callable[[], datetime]

ENGINE_DISTRIBUTION = "ai-dev-orchestrator"
OPT_OUT_VARIABLE = "AIDO_UPDATE_CHECK"
_OFF = frozenset({"0", "false", "no", "off"})
CACHE_TTL = timedelta(hours=24)
_CACHE_SCHEMA = 1
REQUEST_TIMEOUT_SECONDS = 2.5
#: Two sequential request stages at most (inventory, then registry).
GLOBAL_TIMEOUT_SECONDS = 6.0
_MAX_BODY_BYTES = 1_048_576
_MAX_MODELS = 32

_RELEASES = "https://api.github.com/repos/{}/releases/latest"
AIDO_CODE_RELEASES = _RELEASES.format("yannickameur/aido-code")
ENGINE_RELEASES = _RELEASES.format("yannickameur/ai-dev-orchestrator")
OLLAMA_RELEASES = _RELEASES.format("ollama/ollama")
_REGISTRY = "https://registry.ollama.ai/v2/{}/{}/manifests/{}"


class UpdateStatus(str, Enum):
    UPDATE_AVAILABLE = "update_available"
    UP_TO_DATE = "up_to_date"
    UNKNOWN = "unknown"
    INCOMPATIBLE = "incompatible"


class ChangeEvidence(str, Enum):
    NONE = "none"
    DIGEST_DIFFERS = "digest_differs"


class Subject(str, Enum):
    AIDO_CODE = "aido_code"
    ENGINE = "engine"
    OLLAMA_RUNTIME = "ollama_runtime"
    LOCAL_MODEL = "local_model"


@dataclass(frozen=True, slots=True)
class FrontendInfo:
    """What a frontend says about itself: the engine never imports it."""

    name: str
    version: str
    #: Its declared engine requirement, e.g. ``">=0.2.25,<0.3"``.
    engine_range: str | None = None


@dataclass(frozen=True, slots=True)
class UpdateItem:
    subject: Subject
    name: str
    installed: str | None
    latest: str | None
    status: UpdateStatus
    change: ChangeEvidence
    source_url: str | None
    observed_at: datetime
    from_cache: bool = False
    detail: str | None = None

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("UpdateItem.name must be non-empty")
        if self.observed_at.tzinfo is None:
            raise ValueError("UpdateItem.observed_at must be timezone-aware")
        if self.latest is None and self.status in (UpdateStatus.UPDATE_AVAILABLE, UpdateStatus.INCOMPATIBLE):
            raise ValueError(f"{self.status.value} requires a confirmed latest version")
        if self.change is ChangeEvidence.DIGEST_DIFFERS and (
            self.subject is not Subject.LOCAL_MODEL or self.status is not UpdateStatus.UNKNOWN
        ):
            raise ValueError("a differing digest is only an UNKNOWN local model")


@dataclass(frozen=True, slots=True)
class UpdateReport:
    items: tuple[UpdateItem, ...]
    checked_at: datetime
    #: ``False`` when the operator opted out: nothing was contacted.
    enabled: bool = True


# -- versions ----------------------------------------------------------------

_VERSION = re.compile(
    r"v?(\d+(?:\.\d+)*)(?:[-._]?(a|alpha|b|beta|rc)[-._]?(\d*))?(?:[-._]?post(\d*))?(?:[-._]?dev(\d*))?"
    r"(?:\+[a-z0-9.]+)?",
    re.IGNORECASE,
)
_PRE = {"a": 0, "alpha": 0, "b": 1, "beta": 1, "rc": 2}


def parse_version(text: object) -> tuple | None:
    """A sortable key for the usual PEP 440 forms; ``None`` when unsure."""
    match = _VERSION.fullmatch(text.strip()) if isinstance(text, str) else None
    if match is None:
        return None
    release, pre, pre_number, post, dev = match.groups()
    numbers = [int(part) for part in release.split(".")]
    while len(numbers) > 1 and numbers[-1] == 0:
        numbers.pop()
    if pre is not None:
        stage = (_PRE[pre.lower()], int(pre_number or 0))
    elif dev is not None and post is None:
        stage = (-1, 0)  # 1.0.dev1 precedes 1.0a1
    else:
        stage = (3, 0)
    return (
        tuple(numbers), stage,
        -1 if post is None else int(post or 0),
        (1, 0) if dev is None else (0, int(dev or 0)),
    )


_CLAUSE = re.compile(r"\s*(>=|<=|==|!=|>|<)\s*(\S+)\s*")
_OPERATORS = {
    ">=": lambda a, b: a >= b, "<=": lambda a, b: a <= b, "==": lambda a, b: a == b,
    "!=": lambda a, b: a != b, ">": lambda a, b: a > b, "<": lambda a, b: a < b,
}


def satisfies(version_text: str, specifier: str) -> bool | None:
    """``None`` when the version or the specifier cannot be read."""
    candidate = parse_version(version_text)
    if candidate is None:
        return None
    result = True
    for clause in specifier.split(","):
        match = _CLAUSE.fullmatch(clause)
        bound = parse_version(match.group(2)) if match else None
        if bound is None:
            return None
        result = result and _OPERATORS[match.group(1)](candidate, bound)
    return result


def decide(installed: str | None, latest: str | None, specifier: str | None = None) -> tuple[UpdateStatus, str | None]:
    """The status of ``installed`` given the confirmed ``latest`` release."""
    newest = parse_version(latest)
    if newest is None:
        return UpdateStatus.UNKNOWN, "no confirmed version" if latest is None else "unparseable version"
    current = parse_version(installed)
    if current is None:
        return UpdateStatus.UNKNOWN, "installed version unknown"
    if newest <= current:
        return UpdateStatus.UP_TO_DATE, None
    if specifier and satisfies(latest, specifier) is False:
        return UpdateStatus.INCOMPATIBLE, f"outside the installed range {specifier}"
    return UpdateStatus.UPDATE_AVAILABLE, None


# -- opt-out and cache -------------------------------------------------------

def global_config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME")
    return (Path(base).expanduser() if base else Path.home() / ".config") / "ai-dev-orchestrator" / "config.yaml"


def updates_enabled() -> bool:
    """Opted out by the variable or by ``check_updates: false``; a configuration
    that exists but cannot be read also disables the check."""
    if os.environ.get(OPT_OUT_VARIABLE, "").strip().lower() in _OFF:
        return False
    try:
        text = global_config_path().read_text()
    except FileNotFoundError:
        return True
    except (OSError, UnicodeError):
        return False
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        return False
    if data is None:
        return True
    return isinstance(data, dict) and data.get("check_updates", True) is True


def default_cache_path() -> Path:
    return Path.home() / ".local" / "state" / "ai-dev-orchestrator" / "updates.json"


def _read_cache(path: Path, now: datetime) -> dict[str, dict]:
    try:
        data = json.loads(path.read_text())
        if data["schema"] != _CACHE_SCHEMA:
            return {}
        fresh = {}
        for url, entry in data["entries"].items():
            observed = datetime.fromisoformat(entry["observed_at"])
            value = entry["value"]
            if timedelta(0) <= now - observed < CACHE_TTL and (value is None or isinstance(value, str)):
                fresh[url] = {"observed_at": entry["observed_at"], "value": value}
        return fresh
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return {}


def _write_cache(path: Path, entries: dict[str, dict]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
        try:
            with os.fdopen(descriptor, "w") as handle:
                json.dump({"schema": _CACHE_SCHEMA, "entries": entries}, handle)
            os.replace(temporary, path)
        finally:
            Path(temporary).unlink(missing_ok=True)
    except OSError:
        pass  # A cache that cannot be written only costs the next request.


# -- remote and local facts --------------------------------------------------

class _Unavailable(Exception):
    """A source gave no usable answer; the message is the item's ``detail``."""


@dataclass(frozen=True, slots=True)
class _Fact:
    value: str | None  # ``None``: the source answered that it has nothing (404)
    observed_at: datetime
    from_cache: bool


class _Sources:
    def __init__(self, http_get: HttpGet, clock: Clock, cache: dict[str, dict]) -> None:
        self.http_get = http_get
        self.clock = clock
        self.cache = cache

    async def get(self, url: str) -> bytes:
        try:
            status, body = await asyncio.wait_for(
                self.http_get(url, REQUEST_TIMEOUT_SECONDS), timeout=REQUEST_TIMEOUT_SECONDS,
            )
        except urllib.error.HTTPError as exc:
            raise _Unavailable(f"http {exc.code}") from exc
        except (TimeoutError, asyncio.TimeoutError) as exc:
            raise _Unavailable("timeout") from exc
        except OSError as exc:
            raise _Unavailable("offline") from exc
        except Exception as exc:
            raise _Unavailable(type(exc).__name__) from exc
        if status != 200:
            raise _Unavailable(f"http {status}")
        if len(body) > _MAX_BODY_BYTES:
            raise _Unavailable("response too large")
        return body

    async def remote(self, url: str, read: Callable[[bytes], str]) -> _Fact:
        """One cached remote value. Failures are not cached, a 404 is."""
        entry = self.cache.get(url)
        if entry is not None:
            return _Fact(entry["value"], datetime.fromisoformat(entry["observed_at"]), True)
        try:
            body = await self.get(url)
        except _Unavailable as exc:
            if str(exc) != "http 404":
                raise
            value = None
        else:
            try:
                value = read(body)
            except (ValueError, TypeError, KeyError, UnicodeError) as exc:
                raise _Unavailable("invalid response") from exc
        now = self.clock()
        self.cache[url] = {"observed_at": now.isoformat(), "value": value}
        return _Fact(value, now, False)


def _release_tag(body: bytes) -> str:
    tag = json.loads(body)["tag_name"]
    if not isinstance(tag, str) or not tag.strip() or len(tag) > 64:
        raise ValueError("no tag_name")
    return tag.strip().removeprefix("v")


async def _release_item(
    sources: _Sources, subject: Subject, name: str, url: str, installed: str | None,
    specifier: str | None = None,
) -> UpdateItem:
    latest, observed_at, from_cache = None, sources.clock(), False
    try:
        fact = await sources.remote(url, _release_tag)
    except _Unavailable as exc:
        status, detail = UpdateStatus.UNKNOWN, str(exc)
    else:
        latest, observed_at, from_cache = fact.value, fact.observed_at, fact.from_cache
        status, detail = decide(installed, latest, specifier)
        if latest is None:
            detail = "no published release"
    return UpdateItem(
        subject=subject, name=name, installed=installed, latest=latest, status=status,
        change=ChangeEvidence.NONE, source_url=url, observed_at=observed_at, from_cache=from_cache, detail=detail,
    )


async def _runtime_item(sources: _Sources, endpoint: str) -> UpdateItem:
    installed = problem = None
    try:
        installed = json.loads(await sources.get(f"{endpoint}/api/version"))["version"]
        if not isinstance(installed, str) or len(installed) > 64:
            installed, problem = None, "invalid local response"
    except _Unavailable as exc:
        problem = f"local Ollama: {exc}"
    except (ValueError, TypeError, KeyError, UnicodeError):
        problem = "invalid local response"
    item = await _release_item(sources, Subject.OLLAMA_RUNTIME, "ollama", OLLAMA_RELEASES, installed)
    if problem is None:
        return item
    return UpdateItem(
        subject=item.subject, name=item.name, installed=None, latest=item.latest, status=UpdateStatus.UNKNOWN,
        change=ChangeEvidence.NONE, source_url=item.source_url, observed_at=item.observed_at,
        from_cache=item.from_cache, detail=problem,
    )


def _manifest_url(model: str) -> str | None:
    """Only names the public registry serves; another host is never contacted."""
    repository, _, tag = normalize_model_name(model).rpartition(":")
    parts = repository.split("/")
    if len(parts) == 1:
        parts = ["library", *parts]
    if len(parts) != 2 or "." in parts[0] or ":" in parts[0] or tag.endswith("cloud"):
        return None
    if not all(re.fullmatch(r"[A-Za-z0-9._-]+", part) for part in (*parts, tag)):
        return None
    return _REGISTRY.format(parts[0], parts[1], tag)


async def _model_item(sources: _Sources, model: str, digest: str) -> UpdateItem:
    url = _manifest_url(model)
    latest, observed_at, from_cache = None, sources.clock(), False
    status, change, detail = UpdateStatus.UNKNOWN, ChangeEvidence.NONE, "not from the Ollama registry"
    if url is not None:
        try:
            fact = await sources.remote(url, lambda body: hashlib.sha256(body).hexdigest())
        except _Unavailable as exc:
            detail = str(exc)
        else:
            observed_at, from_cache = fact.observed_at, fact.from_cache
            if fact.value is None:
                detail = "not in the Ollama registry"
            else:
                latest = fact.value[:12]
                if fact.value == digest:
                    status, detail = UpdateStatus.UP_TO_DATE, None
                else:
                    change = ChangeEvidence.DIGEST_DIFFERS
                    detail = "digest differs, which gives no version order"
    return UpdateItem(
        subject=Subject.LOCAL_MODEL, name=model, installed=digest[:12], latest=latest, status=status,
        change=change, source_url=url, observed_at=observed_at, from_cache=from_cache, detail=detail,
    )


async def _model_items(sources: _Sources, endpoint: str) -> list[UpdateItem]:
    state = await OllamaAdapter(
        base_url=endpoint, timeout_seconds=REQUEST_TIMEOUT_SECONDS, http_get=sources.http_get,
        clock=sources.clock,
    ).probe()
    installed = sorted(state.installed_digests)
    return list(await asyncio.gather(*(_model_item(sources, *model) for model in installed[:_MAX_MODELS])))


def ollama_endpoint() -> str:
    """The native API of the endpoint Codex is pointed at."""
    base = os.environ.get("CODEX_OSS_BASE_URL", "http://localhost:11434").rstrip("/")
    return base.removesuffix("/v1")


def _engine_version() -> str | None:
    try:
        return installed_version(ENGINE_DISTRIBUTION)
    except PackageNotFoundError:
        return None


async def _collect(sources: _Sources, endpoint: str, frontend: FrontendInfo | None) -> list[UpdateItem]:
    checks = []
    if frontend is not None:
        checks.append(_release_item(sources, Subject.AIDO_CODE, frontend.name, AIDO_CODE_RELEASES, frontend.version))
    checks.append(_release_item(
        sources, Subject.ENGINE, ENGINE_DISTRIBUTION, ENGINE_RELEASES, _engine_version(),
        frontend.engine_range if frontend is not None else None,
    ))
    checks.append(_runtime_item(sources, endpoint))
    checks.append(_model_items(sources, endpoint))
    tasks = [asyncio.ensure_future(check) for check in checks]
    done, pending = await asyncio.wait(tasks, timeout=GLOBAL_TIMEOUT_SECONDS)
    for task in pending:
        task.cancel()
    items: list[UpdateItem] = []
    for task in tasks:
        # An unfinished or broken check is left out rather than guessed.
        if task in done and task.exception() is None:
            result = task.result()
            items.extend(result if isinstance(result, list) else [result])
    return items


def check_updates(
    frontend: FrontendInfo | None = None, *, http_get: HttpGet | None = None, clock: Clock | None = None,
    cache_path: Path | None = None,
) -> UpdateReport:
    """Blocking, bounded, and silent about failures: an item that cannot be
    established is ``UNKNOWN`` with its reason."""
    clock = clock or (lambda: datetime.now(timezone.utc))
    now = clock()
    if not updates_enabled():
        return UpdateReport(items=(), checked_at=now, enabled=False)
    try:
        path = cache_path or default_cache_path()
        cache = _read_cache(path, now)
        before = dict(cache)
        sources = _Sources(http_get or _default_http_get, clock, cache)
        items = asyncio.run(_collect(sources, ollama_endpoint(), frontend))
        if cache != before:
            _write_cache(path, cache)
    except Exception:  # a notice must never break its caller
        items = []
    return UpdateReport(items=tuple(items), checked_at=now)
