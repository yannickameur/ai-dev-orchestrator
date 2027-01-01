"""One disposable systemd unit for Ollama, its runner, Ralph and Codex."""
from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import tomllib
import math
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from urllib.parse import urlsplit
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

logger = logging.getLogger(__name__)
_CGROUP = Path("/sys/fs/cgroup")
_MODEL = re.compile(r"[a-z0-9._-]+(?:/[a-z0-9._-]+){0,2}:[a-z0-9._-]+")
_HASH = re.compile(r"[a-f0-9]{64}")


class LocalAdmissionError(Exception):
    """Inference could not start under the qualified constraints."""


class LocalCleanupError(Exception):
    """The transient unit could not be verified clean."""


def _sha(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _group() -> Path:
    membership = Path("/proc/self/cgroup").read_text().splitlines()
    relative = next((line[4:] for line in membership if line.startswith("0::/")), None)
    if relative is None:
        raise LocalAdmissionError("cgroup v2 is unavailable")
    return _CGROUP / relative


def _available() -> int:
    return int(next(line.split()[1] for line in Path("/proc/meminfo").read_text().splitlines()
                    if line.startswith("MemAvailable:"))) * 1024


def _swap_out() -> int:
    return int(next(line.split()[1] for line in Path("/proc/vmstat").read_text().splitlines()
                    if line.startswith("pswpout ")))


def _stalled() -> bool:
    line = next(line for line in Path("/proc/pressure/memory").read_text().splitlines()
                if line.startswith("full "))
    return float(line.split()[1].split("=")[1]) >= 5


def _budget(group: Path, reserve: int) -> int:
    budget = max(0, _available() - reserve)
    for path in (group, *group.parents):
        if path == _CGROUP:
            break
        current = int((path / "memory.current").read_text())
        for name in ("memory.max", "memory.high"):
            limit = (path / name).read_text().strip()
            if limit != "max":
                budget = min(budget, max(0, int(limit) - current))
    return budget


def _control(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(("systemctl", "--user", *args), capture_output=True, text=True, timeout=5)


@dataclass(frozen=True)
class LocalAdmission:
    supervisor: LocalInferenceSupervisor
    profile: object
    work_item_id: str
    responsibility: str


@dataclass(frozen=True)
class LocalInferenceSupervisor:
    runtime_id: str
    model_store: Path
    ollama: Path
    ollama_sha256: str
    codex: Path
    codex_sha256: str
    codex_home: Path
    codex_config_sha256: str
    codex_instructions_sha256: str
    ralph_sha256: str
    context_window: int
    gpu: bool
    reserve_bytes: int

    @classmethod
    def from_environment(cls) -> LocalInferenceSupervisor | None:
        config = os.environ.get("AIDO_LOCAL_INFERENCE_CONFIG")
        if not config:
            return None
        try:
            endpoint = urlsplit(os.environ.get("CODEX_OSS_BASE_URL", "http://localhost:11434"))
            if endpoint.scheme not in ("http", "https") or endpoint.hostname not in ("localhost", "127.0.0.1", "::1"):
                raise ValueError("the local supervisor requires a loopback inventory endpoint")
            path = Path(config)
            if not path.is_absolute():
                raise ValueError("configuration path must be absolute")
            raw = path.read_bytes()
            data = json.loads(raw)
            for name in ("model_store", "ollama", "codex", "codex_home"):
                data[name] = Path(data[name])
                if not data[name].is_absolute():
                    raise ValueError(f"{name} must be absolute")
            for name in ("ollama_sha256", "codex_sha256", "codex_config_sha256", "codex_instructions_sha256", "ralph_sha256"):
                if not _HASH.fullmatch(data[name]):
                    raise ValueError(f"{name} must be a SHA256")
            if type(data["context_window"]) is not int or data["context_window"] <= 0:
                raise ValueError("invalid context window")
            if type(data["reserve_bytes"]) is not int or data["reserve_bytes"] < 0 or type(data["gpu"]) is not bool:
                raise ValueError("invalid system margin or accelerator")
            return cls(runtime_id=hashlib.sha256(raw).hexdigest(), **data)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            logger.warning("Local inference configuration rejected: %s", type(exc).__name__)
            return None

    def _slice(self) -> Path:
        state = _control("show", "app.slice", "-p", "ControlGroup", "--value")
        if state.returncode or not state.stdout.strip().startswith("/"):
            raise LocalAdmissionError("systemd user app.slice is unavailable")
        return _CGROUP / state.stdout.strip().removeprefix("/")

    def _manifest(self, profile) -> bytes:
        qualification = profile.local_qualification
        if not _MODEL.fullmatch(profile.model) or any(part in (".", "..") for part in profile.model.split("/")):
            raise LocalAdmissionError("local model tag is not supported")
        raw = (self.model_store / "blobs" / f"sha256-{qualification.digest}").read_bytes()
        if hashlib.sha256(raw).hexdigest() != qualification.digest:
            raise LocalAdmissionError("qualified manifest digest mismatch")
        data = json.loads(raw)
        for layer in (data["config"], *data["layers"]):
            digest = layer["digest"].removeprefix("sha256:")
            if not _HASH.fullmatch(digest) or not (self.model_store / "blobs" / f"sha256-{digest}").is_file():
                raise LocalAdmissionError("qualified model blob is unavailable")
        return raw

    def _check(self, profile) -> tuple[Path, bytes, int]:
        qualification = profile.local_qualification
        if (qualification is None or qualification.runtime_id != self.runtime_id
                or qualification.context_window != self.context_window):
            raise LocalAdmissionError("runtime does not match qualification")
        if shutil.which("systemd-run") is None:
            raise LocalAdmissionError("systemd-run is unavailable")
        group = self._slice()
        budget = _budget(group, self.reserve_bytes)
        if budget < qualification.memory_bytes:
            raise LocalAdmissionError("insufficient inference-host memory")
        return group, self._manifest(profile), budget

    def permits(self, profile) -> bool:
        try:
            self._check(profile)
            return True
        except (LocalAdmissionError, OSError, ValueError, TypeError, KeyError, StopIteration, subprocess.SubprocessError):
            return False

    async def run(self, admission: LocalAdmission, args, workspace: Path, timeout: float, env, run, runtime: Path, **observers):
        from orchestrator.posix_subprocess import EXECUTION_MARK_ENV

        profile = admission.profile
        qualification = profile.local_qualification
        if qualification is None or admission.responsibility not in qualification.responsibilities:
            raise LocalAdmissionError("selected responsibility is outside the runtime qualification")
        try:
            group, manifest, budget = self._check(profile)
            config = self.codex_home / "config.toml"
            instructions = Path(tomllib.loads(config.read_text())["model_instructions_file"])
            if not instructions.is_absolute():
                raise LocalAdmissionError("Codex instructions must be pinned by absolute path")
            ralph = Path(shutil.which(args[0]) or args[0]).resolve(strict=True)
            ollama = self.ollama.resolve(strict=True)
            codex = self.codex.resolve(strict=True)
            pins = {
                ralph: self.ralph_sha256, ollama: self.ollama_sha256, codex: self.codex_sha256,
                config: self.codex_config_sha256, instructions: self.codex_instructions_sha256,
            }
            for path, digest in pins.items():
                if _sha(path) != digest:
                    raise LocalAdmissionError("qualified binary or Codex configuration changed")
        except (OSError, ValueError, TypeError, KeyError, StopIteration, subprocess.SubprocessError) as exc:
            raise LocalAdmissionError("inference preflight failed") from exc

        unit = f"aido-local-{uuid4().hex}.service"
        store = runtime / "models"
        model_path, tag = profile.model.rsplit(":", 1)
        if "/" not in model_path:
            model_path = f"library/{model_path}"
        path = store / "manifests" / "registry.ollama.ai" / model_path / tag
        path.parent.mkdir(parents=True)
        path.write_bytes(manifest)
        (store / "blobs").symlink_to(self.model_store / "blobs", target_is_directory=True)
        # Pin the executable Codex located by Ralph independently of the caller's PATH.
        bin_dir = runtime / "bin"
        bin_dir.mkdir()
        (bin_dir / "codex").symlink_to(codex)
        (bin_dir / "ralph").symlink_to(ralph)
        cap = qualification.memory_bytes
        deadline = min(timeout, qualification.timeout_seconds)
        spec = runtime / "local-launch.json"
        spec.write_text(json.dumps(dict(
            args=[str(ralph), *args[1:]], cwd=str(workspace), ollama=str(ollama),
            pins={str(path): digest for path, digest in pins.items()},
            store=str(store), model=profile.model, digest=qualification.digest,
            context=self.context_window, gpu=self.gpu, cap=cap, reserve=self.reserve_bytes,
            runtime_id=self.runtime_id, preflight_budget=budget, manifest=str(path), env={
                **env, "CODEX_HOME": str(self.codex_home),
                "PATH": os.pathsep.join((str(bin_dir), os.environ.get("PATH", os.defpath))),
            },
        )))
        argv = [
            "systemd-run", "--user", "--wait", "--pipe", "--collect", f"--unit={unit}",
            "--slice=app.slice", "-p", f"MemoryMax={cap}", "-p", "MemorySwapMax=0",
            "-p", "OOMPolicy=kill", "-p", "KillMode=control-group", "-p", "TimeoutStopSec=3s",
            "-p", f"RuntimeMaxSec={math.ceil(deadline)}", "-p", "PrivateNetwork=yes",
            "-p", "NoNewPrivileges=yes", "-p", "ReadOnlyPaths=/sys/fs/cgroup",
            "-p", f"InaccessiblePaths=/run/user/{os.getuid()}/bus",
            "-p", "ReadOnlyPaths=" + " ".join(map(str, (store, self.model_store, *pins))),
        ]
        if EXECUTION_MARK_ENV in env:
            argv.append(f"--setenv={EXECUTION_MARK_ENV}={env[EXECUTION_MARK_ENV]}")
        argv.extend((sys.executable, str(Path(__file__).resolve()), str(spec)))
        try:
            unit_status, stdout, stderr = await run(argv, workspace, deadline, **observers)
            if unit_status != 0:
                raise LocalAdmissionError("guarded inference failed supervision")
            try:
                ralph_status = int((runtime / "supervision-complete").read_text())
            except (OSError, ValueError) as exc:
                raise LocalAdmissionError("guarded inference ended without a supervision receipt") from exc
            return ralph_status, stdout, stderr
        finally:
            try:
                _control("stop", unit)
                membership = group / unit / "cgroup.events"
                if membership.exists() and "populated 1" in membership.read_text().splitlines():
                    raise LocalCleanupError("inference unit still contains processes")
            except FileNotFoundError:
                # The transient cgroup may be collected between exists() and the read.
                if (group / unit).exists():
                    raise LocalCleanupError("inference cleanup is unverified")
            except (OSError, subprocess.SubprocessError) as exc:
                raise LocalCleanupError("inference cleanup is unverified") from exc


def _bootstrap(spec: Path) -> int:
    data = json.loads(spec.read_text())
    group = _group()
    cap = data["cap"]
    if (int((group / "memory.max").read_text()) != cap
            or int((group / "memory.swap.max").read_text()) != 0
            or (group / "memory.oom.group").read_text().strip() != "1"
            or _budget(group.parent, data["reserve"]) < cap):
        raise LocalAdmissionError("hard cap or available memory changed before launch")
    if any(_sha(Path(path)) != digest for path, digest in data["pins"].items()):
        raise LocalAdmissionError("qualified binary or configuration changed inside the unit")
    manifest = Path(data["manifest"])
    if _sha(manifest) != data["digest"]:
        raise LocalAdmissionError("isolated manifest digest changed")
    entries = json.loads(manifest.read_text())
    for entry in (entries["config"], *entries["layers"]):
        digest = entry["digest"].removeprefix("sha256:")
        if not _HASH.fullmatch(digest) or _sha(Path(data["store"]) / "blobs" / f"sha256-{digest}") != digest:
            raise LocalAdmissionError("isolated model blob digest mismatch")
    host = "127.0.0.1:11434"
    base = f"http://{host}"
    env = {
        "HOME": os.environ["HOME"], "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1",
        **data["env"], "CODEX_OSS_BASE_URL": f"{base}/v1", "OLLAMA_HOST": host,
        "OLLAMA_MODELS": data["store"], "OLLAMA_NOPRUNE": "true", "OLLAMA_CONTEXT_LENGTH": str(data["context"]),
        "OLLAMA_NUM_PARALLEL": "1", "OLLAMA_MAX_LOADED_MODELS": "1",
        "OLLAMA_VULKAN": str(int(data["gpu"])), "OLLAMA_IGPU_ENABLE": str(int(data["gpu"])),
        "LLAMA_ARG_CACHE_RAM": "0", "LLAMA_ARG_CTX_CHECKPOINTS": "0",
    }
    if not data["gpu"]:
        env["CUDA_VISIBLE_DEVICES"] = "-1"

    def api(route, payload=None, timeout=2):
        body = None if payload is None else json.dumps(payload).encode()
        with urllib.request.urlopen(base + route, body, timeout=timeout) as response:
            return json.load(response)

    def checked_model():
        models = api("/api/ps")["models"]
        if len(models) != 1:
            raise LocalAdmissionError("exactly one qualified model must be loaded")
        model = models[0]
        if (model["digest"] != data["digest"] or model["context_length"] != data["context"]
                or model["size_vram"] != (model["size"] if data["gpu"] else 0)):
            raise LocalAdmissionError("loaded digest, context or accelerator differs from qualification")
        return model

    started = time.monotonic()
    available = _available()
    swap_out = _swap_out()
    loaded = {}
    with (spec.parent / "ollama.log").open("wb") as log:
        server = subprocess.Popen([data["ollama"], "serve"], env=env, stdout=log, stderr=log)
        try:
            for _ in range(50):
                try:
                    models = api("/api/tags")["models"]
                    break
                except OSError:
                    if server.poll() is not None:
                        raise LocalAdmissionError("isolated Ollama exited")
                    time.sleep(0.1)
            else:
                raise LocalAdmissionError("isolated Ollama is unavailable")
            if len(models) != 1 or models[0]["name"] != data["model"] or models[0]["digest"] != data["digest"]:
                raise LocalAdmissionError("isolated Ollama reported the wrong model or digest")
            if _budget(group.parent, data["reserve"]) < cap:
                raise LocalAdmissionError("insufficient memory immediately before model load")
            api("/api/generate", dict(model=data["model"], prompt="", keep_alive=-1), timeout=60)
            loaded = checked_model()
            ralph = subprocess.Popen(data["args"], env=env, cwd=data["cwd"])
            pressure_since = None
            while ralph.poll() is None:
                current = _available()
                available = min(available, current)
                if current < data["reserve"] and _swap_out() > swap_out and _stalled():
                    pressure_since = pressure_since or time.monotonic()
                    if time.monotonic() - pressure_since >= 3:
                        raise LocalAdmissionError("sustained inference-host memory pressure")
                else:
                    pressure_since = None
                time.sleep(0.25)
            checked_model()
            with (spec.parent / "supervision-complete").open("x") as receipt:
                receipt.write(str(ralph.returncode))
            return 0
        finally:
            report = dict(
                runtime_id=data["runtime_id"], digest=data["digest"], cap_bytes=cap,
                memory_peak_bytes=int((group / "memory.peak").read_text()),
                preflight_budget_bytes=data["preflight_budget"],
                elapsed_seconds=round(time.monotonic() - started, 3),
                cgroup=str(group.relative_to(_CGROUP)), ollama_pid=server.pid,
                context=data["context"], gpu=data["gpu"], vram_bytes=loaded.get("size_vram"),
                min_host_available_bytes=available,
            )
            print("AIDO local inference " + json.dumps(report), file=sys.stderr, flush=True)
            # systemd reaps the entire cgroup, including the runner and tools.
            server.terminate()


if __name__ == "__main__":
    try:
        fd = os.open(f"/run/user/{os.getuid()}/aido-inference.lock",
                     os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise LocalAdmissionError("another AIDO inference is active on this host") from exc
            sys.exit(_bootstrap(Path(sys.argv[1])))
    except (LocalAdmissionError, OSError, ValueError, KeyError, TypeError) as exc:
        sys.exit(f"AIDO local admission refused: {exc}")
