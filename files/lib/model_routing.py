#!/usr/bin/env python3
"""Deterministic, opt-in subagent model routing for opencode-parallel-workflow.

This module keeps routing decisions separate from live provider discovery:

- load_config() validates the workflow-owned model-routing.json file.
- resolve_config() evaluates the configured preferences against a ModelCatalog
  (from OpenCodeDiscovery or a fake in tests) and never raises on discovery
  failure; it reports native-inheritance fallback instead.
- build_overlay()/merge_config_content()/build_launch_env() construct the
  process-scoped OPENCODE_CONFIG_CONTENT overlay for the five designated
  subagents only.

Only exact provider/model identities and explicitly requested variants match.
There is no fuzzy matching, no cross-provider or cross-variant fallback, and no
hardcoded provider or model names in the resolver.
"""
from __future__ import annotations

import base64
import copy
import http.client
import json
import os
import secrets
import signal
import socket
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

SUBAGENT_AGENTS = ("explore", "general", "implementer", "reviewer", "scribe")

DEFAULT_STRATEGY = "first-available"
DEFAULT_FALLBACK = "inherit"
SUPPORTED_STRATEGIES = ("first-available",)
SUPPORTED_FALLBACKS = ("inherit",)


class RoutingError(Exception):
    """Base exception for model-routing errors."""


class ConfigError(RoutingError):
    """The routing configuration file is missing pieces or is malformed."""


class DiscoveryError(RoutingError):
    """Live model discovery failed or returned an unusable catalog."""


class OverlayError(RoutingError):
    """The process-scoped config overlay could not be built or merged."""


@dataclass
class ModelPreference:
    model: str
    provider_id: str
    model_id: str
    variant: Optional[str] = None

    @property
    def ref(self) -> str:
        return f"{self.model}#{self.variant}" if self.variant else self.model


@dataclass
class RoutingConfig:
    enabled: bool
    strategy: str
    preferred_models: List[ModelPreference]
    fallback: str
    path: Optional[Path] = None


@dataclass
class ModelInfo:
    provider_id: str
    model_id: str
    variants: Sequence[Any] = ()
    enabled: bool = True
    status: str = ""

    @property
    def key(self) -> str:
        return f"{self.provider_id}/{self.model_id}"


@dataclass
class ProviderInfo:
    id: str
    activation: str = "auto"


@dataclass
class ModelCatalog:
    models: List[ModelInfo] = field(default_factory=list)
    providers: List[ProviderInfo] = field(default_factory=list)


@dataclass
class CandidateResult:
    preference: ModelPreference
    eligible: bool
    reason: str


@dataclass
class Resolution:
    config_path: Optional[Path]
    enabled: bool
    strategy: str
    fallback: str
    candidates: List[CandidateResult]
    selected: Optional[ModelPreference]
    fallback_reason: Optional[str]
    discovery_error: Optional[str]
    models_discovered: int

    @property
    def selected_model(self) -> Optional[str]:
        return self.selected.model if self.selected is not None else None

    @property
    def selected_variant(self) -> Optional[str]:
        return self.selected.variant if self.selected is not None else None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "configPath": str(self.config_path) if self.config_path is not None else None,
            "routing": "enabled" if self.enabled else "disabled",
            "strategy": self.strategy,
            "fallback": self.fallback,
            "preferredModels": [
                {
                    "model": candidate.preference.model,
                    "variant": candidate.preference.variant,
                    "eligible": bool(candidate.eligible),
                    "reason": candidate.reason,
                }
                for candidate in self.candidates
            ],
            "selected": (
                {
                    "model": self.selected.model,
                    "variant": self.selected.variant,
                }
                if self.selected is not None
                else None
            ),
            "fallbackReason": self.fallback_reason,
            "discovery": {
                "modelsFound": int(self.models_discovered),
                "error": self.discovery_error,
            },
        }


def default_config_path(env: Optional[Mapping[str, str]] = None) -> Path:
    """Return the workflow-owned routing config path for this environment."""
    source = os.environ if env is None else env
    xdg = source.get("XDG_CONFIG_HOME")
    if xdg:
        config_home = Path(xdg)
    else:
        home = source.get("HOME")
        config_home = (Path(home) if home else Path.home()) / ".config"
    return config_home / "opencode-parallel-workflow" / "model-routing.json"


def _validate_model_ref(model: Any, where: str) -> Tuple[str, str]:
    if not isinstance(model, str):
        raise ConfigError(f"{where} must be a string in 'provider/model' form")
    if not model:
        raise ConfigError(f"{where} must not be empty; use 'provider/model'")
    if "#" in model:
        raise ConfigError(
            f"{where} ({model!r}) must not contain '#'; set the optional 'variant' field separately"
        )
    if any(ch.isspace() for ch in model):
        raise ConfigError(f"{where} ({model!r}) must not contain whitespace")
    if model.count("/") != 1:
        raise ConfigError(
            f"{where} ({model!r}) must have exactly one '/' in 'provider/model' form"
        )
    provider_id, model_id = model.split("/", 1)
    if not provider_id or not model_id:
        raise ConfigError(
            f"{where} ({model!r}) must have non-empty provider and model parts"
        )
    return provider_id, model_id


def _validate_variant(variant: Any, where: str) -> str:
    if not isinstance(variant, str):
        raise ConfigError(f"{where} must be a non-empty string")
    if not variant:
        raise ConfigError(f"{where} must not be empty when present")
    if "#" in variant:
        raise ConfigError(f"{where} ({variant!r}) must not contain '#'")
    if variant != variant.strip() or any(ch.isspace() for ch in variant):
        raise ConfigError(f"{where} ({variant!r}) must not contain whitespace")
    return variant


def _parse_preferences(raw: Any, path: Path) -> List[ModelPreference]:
    if not isinstance(raw, list):
        raise ConfigError(f"{path}: 'modelRouting.preferredModels' must be a list")
    preferences: List[ModelPreference] = []
    for index, entry in enumerate(raw):
        where = f"{path}: modelRouting.preferredModels[{index}]"
        if not isinstance(entry, dict):
            raise ConfigError(
                f"{where} must be an object with a 'model' field and optional 'variant' field"
            )
        if "model" not in entry:
            raise ConfigError(f"{where} is missing required field 'model'")
        provider_id, model_id = _validate_model_ref(entry["model"], f"{where}.model")
        variant: Optional[str] = None
        if "variant" in entry:
            variant = _validate_variant(entry["variant"], f"{where}.variant")
        preferences.append(
            ModelPreference(
                model=entry["model"],
                provider_id=provider_id,
                model_id=model_id,
                variant=variant,
            )
        )
    return preferences


def load_config(path: Optional[Any] = None) -> RoutingConfig:
    """Load and validate the routing config. A missing file means disabled."""
    config_path = Path(path) if path is not None else default_config_path()
    if not config_path.exists():
        return RoutingConfig(
            enabled=False,
            strategy=DEFAULT_STRATEGY,
            preferred_models=[],
            fallback=DEFAULT_FALLBACK,
            path=config_path,
        )
    try:
        text = config_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"{config_path}: cannot read routing config: {exc}") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ConfigError(
            f"{config_path}: invalid JSON at line {exc.lineno} column {exc.colno} "
            f"(char {exc.pos}): {exc.msg}"
        ) from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{config_path}: top-level value must be a JSON object")
    if "modelRouting" not in data:
        raise ConfigError(f"{config_path}: missing 'modelRouting' object")
    routing = data["modelRouting"]
    if not isinstance(routing, dict):
        raise ConfigError(f"{config_path}: 'modelRouting' must be an object")
    if "enabled" not in routing:
        raise ConfigError(
            f"{config_path}: missing required boolean 'modelRouting.enabled'"
        )
    enabled = routing["enabled"]
    if not isinstance(enabled, bool):
        raise ConfigError(
            f"{config_path}: 'modelRouting.enabled' must be a boolean (true or false)"
        )

    strategy = routing.get("strategy", DEFAULT_STRATEGY)
    if not isinstance(strategy, str):
        raise ConfigError(f"{config_path}: 'modelRouting.strategy' must be a string")
    if strategy not in SUPPORTED_STRATEGIES:
        supported = ", ".join(SUPPORTED_STRATEGIES)
        raise ConfigError(
            f"{config_path}: unsupported strategy {strategy!r} "
            f"(supported strategies: {supported})"
        )

    fallback = routing.get("fallback", DEFAULT_FALLBACK)
    if not isinstance(fallback, str):
        raise ConfigError(f"{config_path}: 'modelRouting.fallback' must be a string")
    if fallback not in SUPPORTED_FALLBACKS:
        supported = ", ".join(SUPPORTED_FALLBACKS)
        raise ConfigError(
            f"{config_path}: unsupported fallback {fallback!r} "
            f"(supported fallbacks: {supported})"
        )

    if "preferredModels" in routing:
        preferences = _parse_preferences(routing["preferredModels"], config_path)
    elif enabled:
        raise ConfigError(
            f"{config_path}: 'modelRouting.preferredModels' is required when "
            "model routing is enabled (use [] to always inherit)"
        )
    else:
        preferences = []

    return RoutingConfig(
        enabled=enabled,
        strategy=strategy,
        preferred_models=preferences,
        fallback=fallback,
        path=config_path,
    )


def _variant_ids(model: Any) -> List[str]:
    raw = getattr(model, "variants", ()) or ()
    if isinstance(raw, str):
        return [raw]
    result: List[str] = []
    for item in raw:
        if isinstance(item, str):
            result.append(item)
        elif isinstance(item, dict):
            value = item.get("id")
            if isinstance(value, str):
                result.append(value)
    return result


def _evaluate_candidate(
    preference: ModelPreference,
    models_by_key: Mapping[str, Any],
    providers_by_id: Mapping[str, Any],
) -> Tuple[bool, str]:
    model = models_by_key.get(preference.model)
    if model is None:
        return False, "model not in effective list"
    if not bool(getattr(model, "enabled", False)):
        return False, "model disabled"
    provider = providers_by_id.get(preference.provider_id)
    if provider is None:
        return False, "provider unavailable"
    if getattr(provider, "activation", None) == "disabled":
        return False, "provider disabled"
    if preference.variant is not None:
        variants = _variant_ids(model)
        if preference.variant not in variants:
            available = ", ".join(variants) if variants else "none"
            return (
                False,
                f"variant {preference.variant!r} unsupported (available: {available})",
            )
    return True, "eligible"


def _disabled_resolution(config: RoutingConfig) -> Resolution:
    candidates = [
        CandidateResult(preference=pref, eligible=False, reason="routing disabled")
        for pref in config.preferred_models
    ]
    return Resolution(
        config_path=config.path,
        enabled=False,
        strategy=config.strategy,
        fallback=config.fallback,
        candidates=candidates,
        selected=None,
        fallback_reason=None,
        discovery_error=None,
        models_discovered=0,
    )


def resolve_config(config: RoutingConfig, discovery: Any) -> Resolution:
    """Resolve the first eligible preferred model, or inherit safely.

    Any discovery failure or malformed/empty catalog is converted into a
    native-inheritance fallback rather than raised.
    """
    if not config.enabled:
        return _disabled_resolution(config)

    discovery_error: Optional[str] = None
    catalog: Any = None
    try:
        if isinstance(discovery, ModelCatalog):
            catalog = discovery
        elif discovery is None:
            raise DiscoveryError("no model discovery is available")
        elif hasattr(discovery, "discover"):
            catalog = discovery.discover()
        elif callable(discovery):
            catalog = discovery()
        else:
            raise DiscoveryError("discovery object has no discover() method")
        if not hasattr(catalog, "models") or not hasattr(catalog, "providers"):
            raise DiscoveryError("discovery returned an invalid model catalog")
        raw_models = list(catalog.models)
        raw_providers = list(catalog.providers)
        for item in raw_models:
            if not isinstance(item, ModelInfo):
                raise DiscoveryError("discovery returned an invalid model entry")
        for item in raw_providers:
            if not isinstance(item, ProviderInfo):
                raise DiscoveryError("discovery returned an invalid provider entry")
    except Exception as exc:  # discovery failures must never escape resolution
        if isinstance(exc, DiscoveryError):
            discovery_error = str(exc) or "model discovery failed"
        else:
            discovery_error = f"{type(exc).__name__}: {exc}"
        raw_models = []
        raw_providers = []

    models_discovered = len(raw_models) if discovery_error is None else 0

    if discovery_error is not None:
        candidates = [
            CandidateResult(
                preference=pref, eligible=False, reason="discovery failed"
            )
            for pref in config.preferred_models
        ]
        fallback_reason = (
            f"discovery failed: {discovery_error}; falling back to inherit"
        )
        return Resolution(
            config_path=config.path,
            enabled=True,
            strategy=config.strategy,
            fallback=config.fallback,
            candidates=candidates,
            selected=None,
            fallback_reason=fallback_reason,
            discovery_error=discovery_error,
            models_discovered=0,
        )

    models_by_key: Dict[str, Any] = {}
    for model in raw_models:
        key = getattr(model, "key", None)
        if not isinstance(key, str):
            key = f"{model.provider_id}/{model.model_id}"
        models_by_key.setdefault(key, model)
    providers_by_id: Dict[str, Any] = {}
    for provider in raw_providers:
        providers_by_id.setdefault(provider.id, provider)

    candidates: List[CandidateResult] = []
    selected: Optional[ModelPreference] = None
    for preference in config.preferred_models:
        eligible, reason = _evaluate_candidate(
            preference, models_by_key, providers_by_id
        )
        candidates.append(
            CandidateResult(preference=preference, eligible=eligible, reason=reason)
        )
        if eligible and selected is None:
            selected = preference

    if selected is not None:
        return Resolution(
            config_path=config.path,
            enabled=True,
            strategy=config.strategy,
            fallback=config.fallback,
            candidates=candidates,
            selected=selected,
            fallback_reason=None,
            discovery_error=None,
            models_discovered=models_discovered,
        )

    if not raw_models:
        fallback_reason = "model catalog is empty; falling back to inherit"
    elif not config.preferred_models:
        fallback_reason = "no preferred models configured; falling back to inherit"
    else:
        fallback_reason = "no preferred model eligible; falling back to inherit"
    return Resolution(
        config_path=config.path,
        enabled=True,
        strategy=config.strategy,
        fallback=config.fallback,
        candidates=candidates,
        selected=None,
        fallback_reason=fallback_reason,
        discovery_error=None,
        models_discovered=models_discovered,
    )


def build_overlay(selected: Optional[ModelPreference]) -> Dict[str, Any]:
    """Build the v2 agent overlay for exactly the five designated subagents."""
    if selected is None:
        raise OverlayError("cannot build overlay without a selected model")
    model_ref: Dict[str, str] = {
        "providerID": selected.provider_id,
        "model": selected.model_id,
    }
    if selected.variant:
        model_ref["variant"] = selected.variant
    return {
        "agents": {
            name: {"model": dict(model_ref)} for name in SUBAGENT_AGENTS
        }
    }


def strip_jsonc(text: str) -> str:
    """JSON with comments and trailing commas -> plain JSON text."""
    if not isinstance(text, str):
        raise OverlayError("JSONC content must be a string")
    text = text.lstrip("\ufeff")
    out, i, n, in_str = [], 0, len(text), False
    while i < n:
        c = text[i]
        if in_str:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if c == '"':
                in_str = False
            i += 1
        elif c == '"':
            in_str = True
            out.append(c)
            i += 1
        elif text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            if j < 0:
                raise OverlayError("unterminated /* comment in JSONC content")
            i = j + 2
        else:
            out.append(c)
            i += 1
    plain = "".join(out)
    out, i, n, in_str = [], 0, len(plain), False
    while i < n:
        c = plain[i]
        if in_str:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(plain[i + 1])
                i += 2
                continue
            if c == '"':
                in_str = False
        elif c == '"':
            in_str = True
            out.append(c)
        elif c == ",":
            j = i + 1
            while j < n and plain[j] in " \t\r\n":
                j += 1
            if j >= n or plain[j] not in "}]":
                out.append(c)
        else:
            out.append(c)
        i += 1
    return "".join(out)


def _deep_merge(base: Dict[str, Any], overlay: Dict[str, Any]) -> Dict[str, Any]:
    result = copy.deepcopy(base)
    for key, value in overlay.items():
        if (
            key in result
            and isinstance(result[key], dict)
            and isinstance(value, dict)
        ):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def merge_config_content(existing: Optional[str], overlay: Dict[str, Any]) -> str:
    """Merge an overlay into existing OPENCODE_CONFIG_CONTENT JSONC text."""
    if not isinstance(overlay, dict):
        raise OverlayError("overlay must be an object")
    if existing is None or existing == "":
        return json.dumps(overlay, separators=(",", ":"))
    if not isinstance(existing, str):
        raise OverlayError("existing OPENCODE_CONFIG_CONTENT must be a string")
    try:
        plain = strip_jsonc(existing)
    except OverlayError as exc:
        raise OverlayError(
            f"existing OPENCODE_CONFIG_CONTENT is not valid JSONC: {exc}"
        ) from exc
    try:
        existing_obj = json.loads(plain)
    except json.JSONDecodeError as exc:
        raise OverlayError(
            "existing OPENCODE_CONFIG_CONTENT is not valid JSON: "
            f"{exc.msg} at line {exc.lineno} column {exc.colno}"
        ) from exc
    if not isinstance(existing_obj, dict):
        raise OverlayError(
            "existing OPENCODE_CONFIG_CONTENT top level is not a JSON object"
        )
    merged = _deep_merge(existing_obj, overlay)
    return json.dumps(merged, separators=(",", ":"))


def build_launch_env(
    base_env: Optional[Mapping[str, str]], resolution: Optional[Resolution]
) -> Dict[str, str]:
    """Return the environment for launching opencode.

    Fallback/disabled resolutions leave the environment byte-for-byte
    unchanged. Raises OverlayError only when an active overlay cannot merge
    with an existing OPENCODE_CONFIG_CONTENT value.
    """
    env = dict(base_env) if base_env is not None else {}
    if resolution is None or not resolution.enabled or resolution.selected is None:
        return env
    overlay = build_overlay(resolution.selected)
    existing = env.get("OPENCODE_CONFIG_CONTENT")
    env["OPENCODE_CONFIG_CONTENT"] = merge_config_content(existing, overlay)
    return env


def format_report(resolution: Resolution, as_json: bool = False) -> str:
    """Format a diagnostic routing report without secrets or auth details."""
    if as_json:
        return json.dumps(resolution.to_dict(), indent=2)
    lines: List[str] = []
    lines.append(
        "Model routing: " + ("enabled" if resolution.enabled else "disabled")
    )
    lines.append(
        "Config path: "
        + (str(resolution.config_path) if resolution.config_path is not None else "(none)")
    )
    lines.append(f"Strategy: {resolution.strategy}")
    lines.append(f"Fallback: {resolution.fallback}")
    if not resolution.enabled:
        lines.append("Discovery: not run (routing disabled)")
    else:
        lines.append(f"Discovery models: {resolution.models_discovered}")
        lines.append(
            "Discovery error: "
            + (resolution.discovery_error if resolution.discovery_error else "none")
        )
    if resolution.candidates:
        lines.append("Preferred models:")
        for index, candidate in enumerate(resolution.candidates, start=1):
            pref = candidate.preference
            variant = pref.variant if pref.variant is not None else "none"
            status = "eligible" if candidate.eligible else "ineligible"
            lines.append(
                f"  {index}. {pref.model} (variant: {variant}) -> "
                f"{status}: {candidate.reason}"
            )
    else:
        lines.append("Preferred models: (none)")
    if resolution.selected is not None:
        lines.append(f"Selected model: {resolution.selected.model}")
        lines.append(
            "Selected variant: "
            + (
                resolution.selected.variant
                if resolution.selected.variant is not None
                else "none"
            )
        )
    else:
        lines.append("Selected model: none (native inheritance)")
        lines.append("Selected variant: none")
    lines.append(
        "Fallback reason: "
        + (resolution.fallback_reason if resolution.fallback_reason else "none")
    )
    return "\n".join(lines)


def _canonical_variant_ids(model: ModelInfo) -> Tuple[str, ...]:
    return tuple(sorted(_variant_ids(model)))


def _catalog_snapshot(
    models: Sequence[ModelInfo], providers: Sequence[ProviderInfo]
) -> Tuple[Any, Any]:
    model_sig = tuple(
        sorted(
            (
                model.provider_id,
                model.model_id,
                bool(model.enabled),
                model.status,
                _canonical_variant_ids(model),
            )
            for model in models
        )
    )
    provider_sig = tuple(sorted((provider.id, provider.activation) for provider in providers))
    return model_sig, provider_sig


def _parse_models_payload(payload: Any) -> List[ModelInfo]:
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise DiscoveryError("malformed /api/model response")
    models: List[ModelInfo] = []
    for index, entry in enumerate(payload["data"]):
        if not isinstance(entry, dict):
            raise DiscoveryError(f"malformed /api/model entry {index}")
        provider_id = entry.get("providerID")
        model_id = entry.get("id")
        if not isinstance(provider_id, str) or not provider_id:
            raise DiscoveryError(
                f"malformed /api/model entry {index}: missing providerID"
            )
        if not isinstance(model_id, str) or not model_id:
            raise DiscoveryError(f"malformed /api/model entry {index}: missing id")
        enabled = entry.get("enabled", True)
        if not isinstance(enabled, bool):
            raise DiscoveryError(
                f"malformed /api/model entry {index}: enabled is not a boolean"
            )
        status = entry.get("status", "")
        if status is None:
            status = ""
        if not isinstance(status, str):
            raise DiscoveryError(
                f"malformed /api/model entry {index}: status is not a string"
            )
        variants_raw = entry.get("variants", [])
        if variants_raw is None:
            variants_raw = []
        if not isinstance(variants_raw, list):
            raise DiscoveryError(
                f"malformed /api/model entry {index}: variants is not a list"
            )
        variants: List[str] = []
        for variant in variants_raw:
            if isinstance(variant, str):
                variants.append(variant)
            elif isinstance(variant, dict) and isinstance(variant.get("id"), str):
                variants.append(variant["id"])
            else:
                raise DiscoveryError(
                    f"malformed /api/model entry {index}: invalid variant"
                )
        models.append(
            ModelInfo(
                provider_id=provider_id,
                model_id=model_id,
                variants=tuple(variants),
                enabled=enabled,
                status=status,
            )
        )
    return models


def _parse_providers_payload(payload: Any) -> List[ProviderInfo]:
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise DiscoveryError("malformed /api/provider response")
    providers: List[ProviderInfo] = []
    for index, entry in enumerate(payload["data"]):
        if not isinstance(entry, dict):
            raise DiscoveryError(f"malformed /api/provider entry {index}")
        provider_id = entry.get("id")
        if not isinstance(provider_id, str) or not provider_id:
            raise DiscoveryError(
                f"malformed /api/provider entry {index}: missing id"
            )
        activation = entry.get("activation")
        if not isinstance(activation, str) or not activation:
            raise DiscoveryError(
                f"malformed /api/provider entry {index}: missing activation"
            )
        providers.append(ProviderInfo(id=provider_id, activation=activation))
    return providers


class _RetryStartup(Exception):
    pass


def _parse_expected_models_output(output: str) -> frozenset:
    """Parse plain `provider/model` lines from `opencode models --standalone`."""
    if not isinstance(output, str):
        raise DiscoveryError("opencode models output was not text")
    keys = set()
    for index, raw_line in enumerate(output.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        if any(ch.isspace() for ch in line) or line.count("/") != 1:
            raise DiscoveryError(
                f"malformed line {index} from opencode models --standalone"
            )
        provider_id, model_id = line.split("/", 1)
        if not provider_id or not model_id:
            raise DiscoveryError(
                f"malformed line {index} from opencode models --standalone"
            )
        keys.add(line)
    if not keys:
        raise DiscoveryError(
            "opencode models --standalone returned an empty model list"
        )
    return frozenset(keys)


class _SettledCatalogTracker:
    """Accept a catalog only after it matches the settled expected model set."""

    def __init__(self, expected_keys: Sequence[str], required_stable: int = 3) -> None:
        self.expected_keys = frozenset(expected_keys)
        self.required_stable = max(1, int(required_stable))
        self._snapshot: Any = None
        self._stable_count = 0

    def reset(self) -> None:
        self._snapshot = None
        self._stable_count = 0

    def observe(
        self,
        models: Optional[Sequence[ModelInfo]],
        providers: Optional[Sequence[ProviderInfo]],
    ) -> Optional[ModelCatalog]:
        if not models or not providers:
            self.reset()
            return None
        if frozenset(model.key for model in models) != self.expected_keys:
            self.reset()
            return None
        snapshot = _catalog_snapshot(models, providers)
        if snapshot == self._snapshot:
            self._stable_count += 1
        else:
            self._snapshot = snapshot
            self._stable_count = 1
        if self._stable_count >= self.required_stable:
            return ModelCatalog(models=list(models), providers=list(providers))
        return None


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class OpenCodeDiscovery:
    """Discover effective models/providers from a private temporary OpenCode server."""

    def __init__(
        self,
        opencode_bin: str,
        cwd: Optional[str] = None,
        timeout: float = 30.0,
    ) -> None:
        self.opencode_bin = str(opencode_bin)
        self.cwd = cwd
        self.timeout = float(timeout)

    def discover(self) -> ModelCatalog:
        deadline = time.monotonic() + max(self.timeout, 0.1)
        expected_keys = self._expected_model_keys(deadline)
        last_retry: Optional[str] = None
        for _attempt in range(3):
            if time.monotonic() >= deadline:
                break
            try:
                return self._discover_once(deadline, expected_keys)
            except _RetryStartup as exc:
                last_retry = str(exc)
                time.sleep(0.05)
        if last_retry is not None:
            raise DiscoveryError(
                f"failed to start private OpenCode server for discovery: {last_retry}"
            )
        raise DiscoveryError("timed out discovering models from private OpenCode server")

    def _expected_model_keys(self, deadline: float) -> frozenset:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise DiscoveryError(
                "timed out before reading effective model list from opencode models"
            )
        env = os.environ.copy()
        # Keep any pre-existing OPENCODE_CONFIG_CONTENT untouched.
        env["OPENCODE_DISABLE_MODELS_FETCH"] = "1"
        cmd = [self.opencode_bin, "models", "--standalone"]
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=self.cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                start_new_session=True,
            )
        except OSError as exc:
            raise DiscoveryError(
                f"cannot run opencode models for effective model list: {exc}"
            ) from exc
        try:
            stdout, _stderr = proc.communicate(timeout=remaining)
        except subprocess.TimeoutExpired:
            self._terminate(proc)
            try:
                if proc.stdout is not None:
                    proc.stdout.close()
            except OSError:
                pass
            raise DiscoveryError(
                "timed out waiting for opencode models --standalone to return "
                "the effective model list"
            )
        if proc.returncode != 0:
            raise DiscoveryError(
                "opencode models --standalone failed with exit status "
                f"{proc.returncode}"
            )
        return _parse_expected_models_output(stdout or "")

    def _discover_once(
        self, deadline: float, expected_keys: frozenset
    ) -> ModelCatalog:
        port = _free_port()
        password = secrets.token_urlsafe(32)
        env = os.environ.copy()
        # Keep any pre-existing OPENCODE_CONFIG_CONTENT untouched.
        env["OPENCODE_PASSWORD"] = password
        env["OPENCODE_DISABLE_MODELS_FETCH"] = "1"
        cmd = [
            self.opencode_bin,
            "serve",
            "--hostname",
            "127.0.0.1",
            "--port",
            str(port),
        ]
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=self.cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            raise DiscoveryError(
                f"cannot start private OpenCode server: {exc}"
            ) from exc

        try:
            auth = "Basic " + base64.b64encode(
                ("opencode:" + password).encode("utf-8")
            ).decode("ascii")

            info_ready = False
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise _RetryStartup(
                        f"server exited with status {proc.returncode}"
                    )
                status, _payload = self._get_json(port, "/api/info", auth, deadline)
                if status == 200:
                    info_ready = True
                    break
                if status == 401:
                    raise _RetryStartup("server rejected authentication")
                if status is None:
                    time.sleep(0.05)
                else:
                    time.sleep(0.1)
            if not info_ready:
                if proc.poll() is not None:
                    raise _RetryStartup(
                        f"server exited with status {proc.returncode}"
                    )
                raise DiscoveryError(
                    "timed out waiting for private OpenCode server to start"
                )

            tracker = _SettledCatalogTracker(expected_keys, required_stable=3)
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise _RetryStartup(
                        f"server exited with status {proc.returncode}"
                    )
                model_status, model_payload = self._get_json(
                    port, "/api/model", auth, deadline
                )
                provider_status, provider_payload = self._get_json(
                    port, "/api/provider", auth, deadline
                )
                if model_status == 401 or provider_status == 401:
                    raise DiscoveryError(
                        "private OpenCode server rejected authentication"
                    )
                models: Optional[List[ModelInfo]] = None
                providers: Optional[List[ProviderInfo]] = None
                if model_status == 200:
                    models = _parse_models_payload(model_payload)
                if provider_status == 200:
                    providers = _parse_providers_payload(provider_payload)
                if models is None or providers is None:
                    tracker.reset()
                else:
                    accepted = tracker.observe(models, providers)
                    if accepted is not None:
                        return accepted
                time.sleep(0.1)
            raise DiscoveryError(
                "timed out waiting for settled model catalog from private OpenCode server"
            )
        finally:
            self._terminate(proc)

    def _get_json(
        self, port: int, path: str, auth: str, deadline: float
    ) -> Tuple[Optional[int], Any]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None, None
        request_timeout = min(1.0, max(0.05, remaining))
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=request_timeout)
        try:
            conn.request(
                "GET",
                path,
                headers={"Authorization": auth, "Accept": "application/json"},
            )
            response = conn.getresponse()
            status = response.status
            raw = response.read()
        except (OSError, http.client.HTTPException, socket.timeout):
            return None, None
        finally:
            try:
                conn.close()
            except OSError:
                pass
        if status != 200:
            return status, None
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise DiscoveryError(f"malformed JSON from {path}") from exc
        return status, payload

    @staticmethod
    def _terminate(proc: subprocess.Popen) -> None:
        if proc is None:
            return
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            if proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                if proc.poll() is None:
                    try:
                        proc.kill()
                    except OSError:
                        pass
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass


VALUE_GLOBAL_FLAGS = (
    "--server",
    "--session",
    "-s",
    "--prompt",
    "-p",
    "--log-level",
    "--completions",
)
BOOLEAN_GLOBAL_FLAGS = (
    "--standalone",
    "--auto",
    "--continue",
    "-c",
    "--help",
    "-h",
    "--version",
    "-v",
    "--wizard",
    "--print-logs",
)
KNOWN_SUBCOMMANDS = (
    "upgrade",
    "update",
    "uninstall",
    "acp",
    "api",
    "debug",
    "auth",
    "mcp",
    "plugin",
    "models",
    "stats",
    "mini",
    "run",
    "session",
    "service",
    "reload",
    "machine",
    "pair",
    "serve",
)
INJECTABLE_LAUNCH_TARGETS = (
    "root",
    "run",
    "mini",
    "api",
    "debug agents",
    "debug config",
)


@dataclass
class LaunchArgAnalysis:
    target: str
    injectable: bool
    has_standalone: bool
    has_server: bool
    inject_standalone: bool


def analyze_launch_args(args: Sequence[str]) -> LaunchArgAnalysis:
    """Classify OpenCode user arguments for `--standalone` injection.

    Scans only flags before the `--` terminator, skipping global flags and
    their values to find the first positional subcommand. Unknown first
    positionals are treated as a root TUI directory positional.
    """
    tokens = [str(arg) for arg in args]
    positionals: List[str] = []
    has_standalone = False
    has_server = False
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            break
        if token == "--standalone":
            has_standalone = True
            index += 1
            continue
        if token == "--server" or token.startswith("--server="):
            has_server = True
            if token == "--server" and index + 1 < len(tokens):
                index += 2
            else:
                index += 1
            continue
        if token in VALUE_GLOBAL_FLAGS:
            if index + 1 < len(tokens):
                index += 2
            else:
                index += 1
            continue
        if any(
            token.startswith(flag + "=")
            for flag in VALUE_GLOBAL_FLAGS
            if flag.startswith("--")
        ):
            index += 1
            continue
        if token in BOOLEAN_GLOBAL_FLAGS:
            index += 1
            continue
        if token.startswith("-") and token != "-":
            # Unknown flag: skip it without assuming whether it takes a value.
            index += 1
            continue
        positionals.append(token)
        index += 1

    target = "root"
    if positionals:
        first = positionals[0]
        if first in KNOWN_SUBCOMMANDS:
            if first == "debug":
                subcommand = positionals[1] if len(positionals) > 1 else None
                target = f"debug {subcommand}" if subcommand else "debug"
            else:
                target = first
    injectable = target in INJECTABLE_LAUNCH_TARGETS
    inject_standalone = injectable and not has_standalone and not has_server
    return LaunchArgAnalysis(
        target=target,
        injectable=injectable,
        has_standalone=has_standalone,
        has_server=has_server,
        inject_standalone=inject_standalone,
    )


def find_opencode_binary(
    exclude: Optional[Any] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[str]:
    """Find `opencode` in PATH, skipping executables matching `exclude`."""
    source = os.environ if env is None else env
    path_value = source.get("PATH", "")
    excluded: List[str] = []
    if exclude is not None:
        if isinstance(exclude, (str, bytes, os.PathLike)):
            candidates_exclude = [exclude]
        else:
            try:
                candidates_exclude = list(exclude)
            except TypeError:
                candidates_exclude = [exclude]
        for item in candidates_exclude:
            try:
                excluded.append(os.path.realpath(os.path.abspath(os.fspath(item))))
            except (TypeError, ValueError, OSError):
                pass
    for directory in path_value.split(os.pathsep):
        if not directory:
            directory = os.curdir
        candidate = os.path.join(directory, "opencode")
        try:
            if not os.path.isfile(candidate) or not os.access(candidate, os.X_OK):
                continue
            resolved = os.path.realpath(os.path.abspath(candidate))
        except OSError:
            continue
        if any(resolved == blocked for blocked in excluded):
            continue
        return candidate
    return None
