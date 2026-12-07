"""Tests for WorkerRegistry — configurable Worker Registry + Execution
Profiles (Phase 1 / Slice 15).

All tests are offline: real YAML files under pytest's ``tmp_path``, no
network, no subprocess, no Claude/Codex/Ralph invocation anywhere in this
file, and no complexity estimation / quota consumption of any kind
(that's Slices 16/17 — deliberately out of scope here).
"""

from __future__ import annotations

from pathlib import Path
from textwrap import dedent

import pytest

from orchestrator.worker_registry import (
    DuplicateWorkerError,
    InvalidWorkerConfigError,
    WorkerRegistry,
)
from orchestrator.worker_selector import QualityTier, UnknownWorkerError, Worker

VALID_CONFIG = dedent(
    """
    workers:
      - worker_id: alice
        display_name: Alice
        enabled: true
        provider: anthropic
        backend: claude_code
        priority: 100
        capabilities: [development, code_review]
        default_profile_id: standard
        profiles:
          economy:
            quality_tier: SIMPLE
            model: haiku
          standard:
            quality_tier: STANDARD
            model: sonnet

      - worker_id: victor
        display_name: Victor
        enabled: false
        provider: openai
        backend: codex
        priority: 90
        capabilities: [development, code_review]
        profiles:
          standard:
            quality_tier: STANDARD
            model: gpt-5.6-terra
            reasoning_effort: medium
    """
)


def _write(tmp_path: Path, text: str, name: str = "workers.yaml") -> Path:
    path = tmp_path / name
    path.write_text(text)
    return path


class TestLoadValidConfig:
    def test_global_provider_preference_is_opt_in(self, tmp_path: Path) -> None:
        default = WorkerRegistry.load(_write(tmp_path, VALID_CONFIG))
        preferred = WorkerRegistry.load(_write(tmp_path, "selection: {preferred_provider: ollama}\n" + VALID_CONFIG))
        assert default.selection_policy.preferred_provider is None
        assert preferred.selection_policy.preferred_provider == "ollama"

    @pytest.mark.parametrize("selection", ["selection: []", "selection: {preferred_provider: ''}", "selection: {preferred_provider: false}", "selection: {unknown: true}"])
    def test_invalid_global_selection_is_rejected(self, tmp_path: Path, selection: str) -> None:
        with pytest.raises(InvalidWorkerConfigError):
            WorkerRegistry.load(_write(tmp_path, selection + "\n" + VALID_CONFIG))

    def test_loads_multiple_workers(self, tmp_path: Path) -> None:
        registry = WorkerRegistry.load(_write(tmp_path, VALID_CONFIG))
        assert {w.worker_id for w in registry.all_workers()} == {"alice", "victor"}

    def test_multiple_profiles_per_worker(self, tmp_path: Path) -> None:
        registry = WorkerRegistry.load(_write(tmp_path, VALID_CONFIG))
        alice = registry.get("alice")
        assert {p.profile_id for p in alice.profiles} == {"economy", "standard"}

    def test_quality_tier_parsed_from_string(self, tmp_path: Path) -> None:
        registry = WorkerRegistry.load(_write(tmp_path, VALID_CONFIG))
        alice = registry.get("alice")
        assert alice.profile("economy").quality_tier is QualityTier.SIMPLE
        assert alice.profile("standard").quality_tier is QualityTier.STANDARD

    def test_enabled_worker_is_exposed(self, tmp_path: Path) -> None:
        registry = WorkerRegistry.load(_write(tmp_path, VALID_CONFIG))
        assert "alice" in {w.worker_id for w in registry.enabled_workers()}

    def test_disabled_worker_is_not_active(self, tmp_path: Path) -> None:
        registry = WorkerRegistry.load(_write(tmp_path, VALID_CONFIG))
        assert "victor" not in {w.worker_id for w in registry.enabled_workers()}

    def test_disabled_worker_is_still_known(self, tmp_path: Path) -> None:
        registry = WorkerRegistry.load(_write(tmp_path, VALID_CONFIG))
        assert registry.get("victor").worker_id == "victor"
        assert "victor" in {w.worker_id for w in registry.all_workers()}

    def test_get_worker_by_id(self, tmp_path: Path) -> None:
        registry = WorkerRegistry.load(_write(tmp_path, VALID_CONFIG))
        assert registry.get("alice").display_name == "Alice"

    def test_unknown_worker_id_raises(self, tmp_path: Path) -> None:
        registry = WorkerRegistry.load(_write(tmp_path, VALID_CONFIG))
        with pytest.raises(UnknownWorkerError):
            registry.get("nope")

    def test_get_profile_convenience(self, tmp_path: Path) -> None:
        registry = WorkerRegistry.load(_write(tmp_path, VALID_CONFIG))
        assert registry.get_profile("alice", "economy").model == "haiku"

    def test_profiles_are_immutable(self, tmp_path: Path) -> None:
        registry = WorkerRegistry.load(_write(tmp_path, VALID_CONFIG))
        profile = registry.get("alice").profile("standard")
        with pytest.raises(AttributeError):
            profile.model = "changed"

    def test_worker_id_unique_within_a_valid_file(self, tmp_path: Path) -> None:
        registry = WorkerRegistry.load(_write(tmp_path, VALID_CONFIG))
        assert len(registry.all_workers()) == len({w.worker_id for w in registry.all_workers()})

    def test_capabilities_conserved(self, tmp_path: Path) -> None:
        registry = WorkerRegistry.load(_write(tmp_path, VALID_CONFIG))
        assert registry.get("alice").capabilities == frozenset({"development", "code_review"})

    def test_priority_conserved(self, tmp_path: Path) -> None:
        registry = WorkerRegistry.load(_write(tmp_path, VALID_CONFIG))
        assert registry.get("alice").priority == 100
        assert registry.get("victor").priority == 90

    def test_reasoning_effort_none_supported(self, tmp_path: Path) -> None:
        registry = WorkerRegistry.load(_write(tmp_path, VALID_CONFIG))
        assert registry.get("alice").profile("standard").reasoning_effort is None

    def test_reasoning_effort_value_supported(self, tmp_path: Path) -> None:
        registry = WorkerRegistry.load(_write(tmp_path, VALID_CONFIG))
        assert registry.get("victor").profile("standard").reasoning_effort == "medium"

    def test_config_readable_again_after_process_reload(self, tmp_path: Path) -> None:
        path = _write(tmp_path, VALID_CONFIG)
        first = WorkerRegistry.load(path)
        second = WorkerRegistry.load(path)  # simulates a fresh process re-reading the same file
        assert {w.worker_id for w in first.all_workers()} == {w.worker_id for w in second.all_workers()}

    def test_no_model_hardcoded_in_the_engine(self, tmp_path: Path) -> None:
        # The registry must be the only source of model names — never a
        # fallback/default baked into WorkerRegistry itself.
        import inspect

        from orchestrator import worker_registry as worker_registry_module

        source = inspect.getsource(worker_registry_module)
        for forbidden in ("sonnet", "haiku", "gpt-5", "claude-", "gemini"):
            assert forbidden not in source

    def test_default_profile_id_explicit_is_honored(self, tmp_path: Path) -> None:
        registry = WorkerRegistry.load(_write(tmp_path, VALID_CONFIG))
        assert registry.get("alice").default_profile_id == "standard"
        assert registry.get("alice").profile().model == "sonnet"

    def test_single_profile_worker_default_is_auto_resolved(self, tmp_path: Path) -> None:
        registry = WorkerRegistry.load(_write(tmp_path, VALID_CONFIG))
        # victor only declares one profile and sets no explicit default.
        assert registry.get("victor").default_profile_id == "standard"


class TestWorkerRegistryDirectConstruction:
    def test_accepts_a_plain_sequence_of_workers(self) -> None:
        worker = Worker.with_single_profile(
            worker_id="w1", display_name="W", provider="anthropic", backend="claude_code", model="sonnet",
        )
        registry = WorkerRegistry([worker])
        assert registry.get("w1") is worker

    def test_duplicate_worker_id_rejected_on_direct_construction(self) -> None:
        worker = Worker.with_single_profile(
            worker_id="w1", display_name="W", provider="anthropic", backend="claude_code", model="sonnet",
        )
        with pytest.raises(DuplicateWorkerError):
            WorkerRegistry([worker, worker])


class TestFailClosedValidation:
    def test_duplicate_worker_id_in_file_rejected(self, tmp_path: Path) -> None:
        text = dedent(
            """
            workers:
              - worker_id: alice
                display_name: A1
                provider: anthropic
                backend: claude_code
                profiles: {standard: {quality_tier: STANDARD, model: sonnet}}
              - worker_id: alice
                display_name: A2
                provider: anthropic
                backend: claude_code
                profiles: {standard: {quality_tier: STANDARD, model: sonnet}}
            """
        )
        with pytest.raises(DuplicateWorkerError):
            WorkerRegistry.load(_write(tmp_path, text))

    def test_duplicate_profile_id_rejected(self, tmp_path: Path) -> None:
        # YAML mappings can't literally duplicate a key, so this is
        # exercised at the Worker level via WorkerRegistry's own parsing
        # path (a worker whose 'profiles' key collides after case-folding
        # is out of scope) — direct construction covers the real
        # duplicate-profile_id invariant already enforced by Worker itself
        # and reused unchanged by the registry.
        from orchestrator.worker_selector import ExecutionProfile

        with pytest.raises(ValueError, match="duplicate profile_id"):
            Worker(
                worker_id="w1", display_name="W", provider="anthropic", backend="claude_code",
                profiles=(
                    ExecutionProfile(profile_id="p", quality_tier=QualityTier.STANDARD, model="m1"),
                    ExecutionProfile(profile_id="p", quality_tier=QualityTier.STANDARD, model="m2"),
                ),
                default_profile_id="p",
            )

    def test_worker_without_profiles_rejected(self, tmp_path: Path) -> None:
        text = dedent(
            """
            workers:
              - worker_id: alice
                display_name: Alice
                provider: anthropic
                backend: claude_code
                profiles: {}
            """
        )
        with pytest.raises(InvalidWorkerConfigError, match="profile"):
            WorkerRegistry.load(_write(tmp_path, text))

    def test_missing_backend_rejected(self, tmp_path: Path) -> None:
        text = dedent(
            """
            workers:
              - worker_id: alice
                display_name: Alice
                provider: anthropic
                profiles: {standard: {quality_tier: STANDARD, model: sonnet}}
            """
        )
        with pytest.raises(InvalidWorkerConfigError, match="backend"):
            WorkerRegistry.load(_write(tmp_path, text))

    def test_missing_provider_rejected(self, tmp_path: Path) -> None:
        text = dedent(
            """
            workers:
              - worker_id: alice
                display_name: Alice
                backend: claude_code
                profiles: {standard: {quality_tier: STANDARD, model: sonnet}}
            """
        )
        with pytest.raises(InvalidWorkerConfigError, match="provider"):
            WorkerRegistry.load(_write(tmp_path, text))

    def test_missing_model_rejected(self, tmp_path: Path) -> None:
        text = dedent(
            """
            workers:
              - worker_id: alice
                display_name: Alice
                provider: anthropic
                backend: claude_code
                profiles: {standard: {quality_tier: STANDARD}}
            """
        )
        with pytest.raises(InvalidWorkerConfigError, match="model"):
            WorkerRegistry.load(_write(tmp_path, text))

    def test_invalid_quality_tier_rejected(self, tmp_path: Path) -> None:
        text = dedent(
            """
            workers:
              - worker_id: alice
                display_name: Alice
                provider: anthropic
                backend: claude_code
                profiles: {standard: {quality_tier: NOT_A_TIER, model: sonnet}}
            """
        )
        with pytest.raises(InvalidWorkerConfigError, match="quality_tier"):
            WorkerRegistry.load(_write(tmp_path, text))

    def test_empty_capability_string_rejected(self, tmp_path: Path) -> None:
        text = dedent(
            """
            workers:
              - worker_id: alice
                display_name: Alice
                provider: anthropic
                backend: claude_code
                capabilities: [""]
                profiles: {standard: {quality_tier: STANDARD, model: sonnet}}
            """
        )
        with pytest.raises(InvalidWorkerConfigError):
            WorkerRegistry.load(_write(tmp_path, text))

    def test_reasoning_effort_wrong_type_rejected(self, tmp_path: Path) -> None:
        text = dedent(
            """
            workers:
              - worker_id: alice
                display_name: Alice
                provider: anthropic
                backend: claude_code
                profiles: {standard: {quality_tier: STANDARD, model: sonnet, reasoning_effort: 3}}
            """
        )
        with pytest.raises(InvalidWorkerConfigError, match="reasoning_effort"):
            WorkerRegistry.load(_write(tmp_path, text))

    def test_invalid_priority_type_rejected(self, tmp_path: Path) -> None:
        text = dedent(
            """
            workers:
              - worker_id: alice
                display_name: Alice
                provider: anthropic
                backend: claude_code
                priority: "high"
                profiles: {standard: {quality_tier: STANDARD, model: sonnet}}
            """
        )
        with pytest.raises(InvalidWorkerConfigError, match="priority"):
            WorkerRegistry.load(_write(tmp_path, text))

    def test_empty_worker_id_rejected(self, tmp_path: Path) -> None:
        text = dedent(
            """
            workers:
              - worker_id: ""
                display_name: Alice
                provider: anthropic
                backend: claude_code
                profiles: {standard: {quality_tier: STANDARD, model: sonnet}}
            """
        )
        with pytest.raises(InvalidWorkerConfigError):
            WorkerRegistry.load(_write(tmp_path, text))

    def test_malformed_yaml_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(InvalidWorkerConfigError):
            WorkerRegistry.load(_write(tmp_path, "workers: [this is not: valid: yaml: at all"))

    def test_missing_workers_key_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(InvalidWorkerConfigError):
            WorkerRegistry.load(_write(tmp_path, "not_workers: []\n"))


class TestNoSecretsInConfig:
    @pytest.mark.parametrize("bad_key", ["api_key", "apiKey", "token", "secret", "password", "credential"])
    def test_secret_like_field_is_rejected(self, tmp_path: Path, bad_key: str) -> None:
        text = dedent(
            f"""
            workers:
              - worker_id: alice
                display_name: Alice
                provider: anthropic
                backend: claude_code
                {bad_key}: "whatever"
                profiles: {{standard: {{quality_tier: STANDARD, model: sonnet}}}}
            """
        )
        with pytest.raises(InvalidWorkerConfigError, match="secret"):
            WorkerRegistry.load(_write(tmp_path, text))

    def test_valid_config_needs_no_secret_field(self, tmp_path: Path) -> None:
        # Sanity: the reference config file shipped with the project
        # declares no secret-like field anywhere.
        registry = WorkerRegistry.load(_write(tmp_path, VALID_CONFIG))
        assert registry.all_workers()  # loads fine without any credential


class TestShippedExampleConfig:
    def test_config_workers_yaml_loads(self) -> None:
        registry = WorkerRegistry.load(Path("config/workers.yaml"))
        assert {w.worker_id for w in registry.all_workers()} == {
            "alice", "bob", "victor", "oscar", "milo", "juno", "gravity_primary", "gravity_secondary", "kiro",
            "nvidia_opencode",
        }

    def test_config_workers_yaml_workers_are_enabled(self) -> None:
        """Existing production workers stay enabled; Kiro and OpenCode remain opt-in."""
        registry = WorkerRegistry.load(Path("config/workers.yaml"))
        assert len(registry.enabled_workers()) == 8
        assert len(registry.all_workers()) == 10
        assert not registry.get("kiro").enabled
        assert not registry.get("nvidia_opencode").enabled

    def test_kiro_profiles_match_observed_inventory(self) -> None:
        worker = WorkerRegistry.load(Path("config/workers.yaml")).get("kiro")
        assert worker.profile().model == "qwen3-coder-next"
        assert {profile.model for profile in worker.profiles} == {
            "auto", "claude-sonnet-4.5", "claude-haiku-4.5", "deepseek-3.2",
            "minimax-m2.5", "minimax-m2.1", "glm-5", "qwen3-coder-next",
        }
        assert worker.profile("complex").model == "claude-sonnet-4.5"

    def test_config_workers_yaml_worker_pool_is_at_least_two_per_provider(self) -> None:
        """Worker pool fallback (2026-09-17): >= 2 independent workers per
        participating provider, so DEV B selection never has to wait for
        the *other* provider to reset when the author's own provider is
        still available — see ROADMAP.md, "Worker pool". Mistral (milo/
        juno, added post-MVP 0.1, see the Vibe spike (Git history)) and Gravity
        (gravity_primary/gravity_secondary, P20) follow the same rule —
        no single-worker exception remains."""
        registry = WorkerRegistry.load(Path("config/workers.yaml"))
        by_provider: dict[str, list] = {}
        for worker in registry.enabled_workers():
            by_provider.setdefault(worker.provider, []).append(worker)
        assert set(by_provider) == {"anthropic", "openai", "mistral", "gravity"}
        for provider, workers in by_provider.items():
            assert len(workers) >= 2, f"provider {provider!r} has fewer than 2 enabled workers"

    def test_gravity_workers_never_use_gravity_as_a_display_name(self) -> None:
        """P20 product decision (ROADMAP.md): Gravity is the
        provider/backend identifier, never a worker's human display_name —
        exactly two real identities, Arthur (primary) and Nora
        (secondary)."""
        registry = WorkerRegistry.load(Path("config/workers.yaml"))
        primary, secondary = registry.get("gravity_primary"), registry.get("gravity_secondary")
        assert primary.display_name == "Arthur"
        assert secondary.display_name == "Nora"
        assert primary.provider == secondary.provider == "gravity"
        assert primary.backend == secondary.backend == "gravity"
        assert "gravity" not in primary.display_name.lower()
        assert "gravity" not in secondary.display_name.lower()

    def test_config_workers_yaml_secondary_workers_mirror_their_primary(self) -> None:
        """The secondary workers (worker_id bob/oscar) must declare the
        same capabilities/profiles as the primary ones (alice/victor) —
        no artificial functional difference, only priority differs
        (secondary workers are a fallback, not a distinct role); this
        holds regardless of either worker's own display_name."""
        registry = WorkerRegistry.load(Path("config/workers.yaml"))
        for primary_id, secondary_id in (("alice", "bob"), ("victor", "oscar"), ("gravity_primary", "gravity_secondary")):
            primary, secondary = registry.get(primary_id), registry.get(secondary_id)
            assert secondary.provider == primary.provider
            assert secondary.backend == primary.backend
            assert secondary.capabilities == primary.capabilities
            assert secondary.default_profile_id == primary.default_profile_id
            assert secondary.estimator_profile_id == primary.estimator_profile_id
            assert {p.profile_id: (p.quality_tier, p.model, p.reasoning_effort, p.cost_rank) for p in secondary.profiles} == {
                p.profile_id: (p.quality_tier, p.model, p.reasoning_effort, p.cost_rank) for p in primary.profiles
            }
            assert secondary.priority < primary.priority

    def test_config_workers_yaml_has_estimator_profile(self) -> None:
        registry = WorkerRegistry.load(Path("config/workers.yaml"))
        for worker in registry.all_workers():
            assert worker.estimator_profile_id is not None
            worker.profile(worker.estimator_profile_id)  # must resolve without raising
