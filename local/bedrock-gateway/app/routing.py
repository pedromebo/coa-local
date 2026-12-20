"""Model routing: which backend serves a Bedrock model id.

Requests arrive as /p/<profile>/model/<modelId>/<op> (a service points boto3 at
http://bedrock-gateway:8080/p/<profile>) or /model/<modelId>/<op> (profile "default").
The profile lets the same Bedrock model id go to different backends per use case: the
enrichment and KG-build containers use the "bulk" profile, so their Claude Haiku ids are
served by Ollama, while the Serve layer's same id goes to Claude.

routes.yaml holds an ordered list; the first route whose `profile` and `model` regexes
both match wins. Its `targets` are tried in order, skipping a target whose backend is not
configured (Anthropic without ANTHROPIC_API_KEY, openai when LLM_BASE_URL is unset or
its /models check failed at startup, claude-code without the claude binary or a token). A configured target that fails is NOT
skipped: the error goes back to the caller, so a broken backend is visible.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from . import claude_code_backend


@dataclass(frozen=True)
class Target:
    backend: str  # "anthropic" | "openai" | "ollama" | "claude-code"
    model: str
    options: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def parse(cls, raw: str | dict[str, Any]) -> Target:
        if isinstance(raw, str):
            backend, _, model = raw.partition("/")
            return cls(backend, model)
        backend, _, model = raw["target"].partition("/")
        return cls(backend, model, dict(raw.get("options") or {}))


@dataclass(frozen=True)
class Route:
    profile: re.Pattern[str]
    model: re.Pattern[str]
    targets: tuple[Target, ...]
    name: str


class NoRouteError(LookupError):
    pass


class Router:
    def __init__(self, routes: list[Route], available: set[str]) -> None:
        self.routes = routes
        self.available = available

    @classmethod
    def from_file(cls, path: str | Path, available: set[str]) -> Router:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
        routes = []
        for i, r in enumerate(data.get("routes", [])):
            routes.append(
                Route(
                    profile=re.compile(r.get("profile", ".*")),
                    model=re.compile(r.get("model", ".*")),
                    targets=tuple(Target.parse(t) for t in r["targets"]),
                    name=r.get("name", f"route-{i}"),
                )
            )
        return cls(routes, available)

    def resolve(self, profile: str, model_id: str) -> tuple[Route, Target]:
        for route in self.routes:
            if route.profile.fullmatch(profile) and route.model.search(model_id):
                for target in route.targets:
                    if target.backend in self.available:
                        return route, target
                raise NoRouteError(
                    f"route '{route.name}' matched {model_id!r} (profile {profile!r}) but none of its "
                    f"backends is configured: {[t.backend for t in route.targets]}"
                )
        raise NoRouteError(f"no route for model {model_id!r} (profile {profile!r})")


def available_backends() -> set[str]:
    found = {"ollama"}
    if os.environ.get("ANTHROPIC_API_KEY", "").strip():
        found.add("anthropic")
    if claude_code_backend.available():
        found.add("claude-code")
    return found
