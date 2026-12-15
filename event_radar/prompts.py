"""Externalized, versioned prompt management system for event-radar (pure stdlib).

All LLM system prompts and scenario instructions live under ``prompts/*.toml`` so users can
inspect, version, validate, and customize analytical frameworks without touching Python code.

Design invariants:
- Pure Python 3.11+ stdlib (`tomllib` via `event_radar.config.load_toml`).
- Deterministic template rendering using explicit `{{var}}` placeholders (never breaks JSON braces).
- Safe fallback support: callers may supply built-in defaults if a custom prompts dir omits a file.
- Every prompt carries `id` and `version` metadata recorded alongside generated outputs.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from event_radar.config import load_toml, project_root

_PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}")

REQUIRED_PROMPT_IDS: tuple[str, ...] = (
    "l1_extract",
    "daily_brief",
    "ai_research_judgment",
    "mcp_analyst_guide",
)


@dataclass(frozen=True, slots=True)
class PromptSpec:
    """Loaded prompt definition from ``prompts/<id>.toml``."""

    id: str
    version: str
    title: str
    description: str
    system: str
    user_template: str = ""
    scenarios: dict[str, dict[str, str]] = field(default_factory=dict)
    templates: dict[str, dict[str, str]] = field(default_factory=dict)
    guardrails: dict[str, Any] = field(default_factory=dict)
    model_defaults: dict[str, Any] = field(default_factory=dict)
    source_path: str = ""

    def render_system(self, variables: dict[str, str] | None = None) -> str:
        """Render the system prompt by replacing ``{{key}}`` placeholders verbatim."""
        return render_template(self.system, variables or {})

    def render_user(
        self,
        variables: dict[str, str] | None = None,
        *,
        scenario: str | None = None,
    ) -> str:
        """Render user template with optional scenario instructions injected as ``{{scenario_instruction}}``."""
        merged = dict(variables or {})
        if scenario:
            sc = self.get_scenario(scenario)
            merged.setdefault("scenario_label", sc.get("label", scenario))
            merged.setdefault("scenario_instruction", sc.get("instruction", ""))
        return render_template(self.user_template, merged)

    def get_scenario(self, scenario: str) -> dict[str, str]:
        """Return scenario metadata (`label`, `instruction`, etc.) with safe fallback to first scenario."""
        key = str(scenario or "").strip().lower()
        if key in self.scenarios:
            return dict(self.scenarios[key])
        alias = {
            "pre_open": "morning",
            "rolling": "morning",
            "full": "evening",
            "post_close": "evening",
            "session_day": "morning",
        }.get(key, "")
        if alias and alias in self.scenarios:
            return dict(self.scenarios[alias])
        if self.scenarios:
            first_key = next(iter(self.scenarios))
            return dict(self.scenarios[first_key])
        return {"label": key or "default", "instruction": ""}

    def to_summary(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "version": self.version,
            "title": self.title,
            "description": self.description,
            "scenarios": sorted(self.scenarios.keys()),
            "templates": sorted(self.templates.keys()),
            "system_chars": len(self.system),
            "source_path": self.source_path,
        }


def default_prompts_dir() -> Path:
    return project_root() / "prompts"


def render_template(template: str, variables: dict[str, str]) -> str:
    """Safely substitute ``{{key}}`` placeholders without interpreting JSON curly braces."""
    if not template:
        return ""

    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        if key in variables:
            return str(variables[key])
        return match.group(0)

    return _PLACEHOLDER_RE.sub(_replace, template)


def load_prompt(prompt_id: str, prompts_dir: Path | None = None) -> PromptSpec:
    """Load and validate ``prompts/<prompt_id>.toml``."""
    base_dir = Path(prompts_dir) if prompts_dir is not None else default_prompts_dir()
    cleaned_id = prompt_id.strip()
    if not cleaned_id or "/" in cleaned_id or "\\" in cleaned_id or ".." in cleaned_id:
        raise ValueError(f"Invalid prompt_id: {prompt_id!r}")

    path = base_dir / f"{cleaned_id}.toml"
    if not path.is_file():
        raise FileNotFoundError(f"Prompt file not found: {path}")

    raw = load_toml(path)
    spec_id = str(raw.get("id") or cleaned_id).strip()
    version = str(raw.get("version") or "").strip()
    title = str(raw.get("title") or spec_id).strip()
    description = str(raw.get("description") or "").strip()
    system = str(raw.get("system") or "").strip()
    user_template = str(raw.get("user_template") or "").strip()

    if not version:
        raise ValueError(f"Prompt {path.name} missing required 'version' field")
    if not system and not isinstance(raw.get("templates"), dict):
        raise ValueError(f"Prompt {path.name} must define non-empty 'system' or '[templates]'")

    scenarios: dict[str, dict[str, str]] = {}
    raw_scenarios = raw.get("scenarios")
    if isinstance(raw_scenarios, dict):
        for sk, sv in raw_scenarios.items():
            if isinstance(sv, dict):
                scenarios[str(sk).strip().lower()] = {
                    str(k): str(v).strip() for k, v in sv.items() if v is not None
                }

    templates: dict[str, dict[str, str]] = {}
    raw_templates = raw.get("templates")
    if isinstance(raw_templates, dict):
        for tk, tv in raw_templates.items():
            if isinstance(tv, dict):
                templates[str(tk).strip()] = {
                    str(k): str(v).strip() for k, v in tv.items() if v is not None
                }

    guardrails = raw.get("guardrails") if isinstance(raw.get("guardrails"), dict) else {}
    model_defaults = raw.get("model_defaults") if isinstance(raw.get("model_defaults"), dict) else {}

    rel_source = f"prompts/{path.name}"
    return PromptSpec(
        id=spec_id,
        version=version,
        title=title,
        description=description,
        system=system,
        user_template=user_template,
        scenarios=scenarios,
        templates=templates,
        guardrails=dict(guardrails),
        model_defaults=dict(model_defaults),
        source_path=rel_source,
    )


def discover_prompt_files(prompts_dir: Path | None = None) -> list[Path]:
    """Return sorted ``prompts/*.toml`` files."""
    base_dir = Path(prompts_dir) if prompts_dir is not None else default_prompts_dir()
    if not base_dir.is_dir():
        return []
    return sorted(p for p in base_dir.glob("*.toml") if p.is_file())


def list_prompts(prompts_dir: Path | None = None) -> list[PromptSpec]:
    """Load all prompt definitions discovered under ``prompts/``."""
    specs: list[PromptSpec] = []
    for path in discover_prompt_files(prompts_dir):
        specs.append(load_prompt(path.stem, prompts_dir=path.parent))
    return specs


def validate_prompts(prompts_dir: Path | None = None) -> dict[str, str]:
    """Validate all required and discovered prompt files; returns ``{rel_path: 'ok' | 'error:...'}``."""
    base_dir = Path(prompts_dir) if prompts_dir is not None else default_prompts_dir()
    results: dict[str, str] = {}

    seen_ids: set[str] = set()
    for pid in REQUIRED_PROMPT_IDS:
        seen_ids.add(pid)
        rel = f"prompts/{pid}.toml"
        try:
            spec = load_prompt(pid, prompts_dir=base_dir)
            if pid == "ai_research_judgment":
                missing_sc = [s for s in ("morning", "evening", "weekly") if s not in spec.scenarios]
                if missing_sc:
                    results[rel] = f"invalid: missing scenarios {', '.join(missing_sc)}"
                    continue
            results[rel] = "ok"
        except Exception as exc:  # noqa: BLE001
            results[rel] = f"invalid: {exc}"

    for path in discover_prompt_files(base_dir):
        if path.stem in seen_ids:
            continue
        rel = f"prompts/{path.name}"
        try:
            load_prompt(path.stem, prompts_dir=base_dir)
            results[rel] = "ok"
        except Exception as exc:  # noqa: BLE001
            results[rel] = f"invalid: {exc}"

    return results
