"""Manifest schema, loading, saving, and validation for ~/.onerules/manifest.json."""

from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from onerules.paths import SUPPORTED_TOOLS, expand_user_path, home_dir

MANIFEST_FILENAME = "manifest.json"
MANIFEST_VERSION = 1
PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")


class ManifestError(Exception):
    """Raised when manifest.json is missing, malformed, or fails validation."""


@dataclass
class GlobalConfig:
    rules: str = "global/AGENTS.md"
    skills_dir: str = "global/skills"
    agents_dir: str = "global/agents"


@dataclass
class ProjectConfig:
    project_id: str
    path: str
    rules: str
    skills_dir: str
    agents_dir: str

    def resolved_path(self) -> Path:
        """Return the expanded, resolved target project directory."""
        return expand_user_path(self.path)


@dataclass
class Manifest:
    version: int = MANIFEST_VERSION
    tools: list[str] = field(default_factory=lambda: list(SUPPORTED_TOOLS))
    global_config: GlobalConfig = field(default_factory=GlobalConfig)
    projects: dict[str, ProjectConfig] = field(default_factory=dict)


def validate_project_id(project_id: str) -> str:
    """Validate a project identifier against allowed characters."""
    if not isinstance(project_id, str) or not project_id:
        raise ManifestError("Project ID must be a non-empty string.")
    if project_id in {".", ".."} or not PROJECT_ID_RE.match(project_id):
        raise ManifestError(
            f"Invalid project ID {project_id!r}: must match [A-Za-z0-9._-]+ and not be '.' or '..'."
        )
    return project_id


def sanitize_project_id(raw: str) -> str:
    """Derive a valid project ID from a directory name."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", raw.strip()).strip(".-")
    return cleaned or "project"


def resolve_vault_subpath(vault_dir: Path, rel_path: str, label: str = "path") -> Path:
    """Resolve a relative source path inside the vault, rejecting traversal outside vault_dir."""
    if not isinstance(rel_path, str) or not rel_path.strip():
        raise ManifestError(f"Invalid {label}: must be a non-empty relative path.")
    candidate = Path(rel_path)
    if candidate.is_absolute() or candidate.drive or candidate.root:
        raise ManifestError(f"Invalid {label} {rel_path!r}: must be relative to the vault.")
    vault_root = vault_dir.resolve()
    resolved = (vault_root / candidate).resolve()
    if resolved == vault_root or not resolved.is_relative_to(vault_root):
        raise ManifestError(
            f"Invalid {label} {rel_path!r}: path escapes the vault directory."
        )
    return resolved


def validate_project_target_path(project_path: Path, vault_dir: Path) -> None:
    """Ensure a project target path does not overlap the vault directory or home directory."""
    resolved_proj = project_path.resolve()
    vault_root = vault_dir.resolve()
    home = home_dir()

    if resolved_proj == vault_root or resolved_proj.is_relative_to(vault_root):
        raise ManifestError(
            f"Project path {resolved_proj} cannot be equal to or inside vault directory {vault_root}."
        )
    if resolved_proj == home:
        raise ManifestError(
            f"Project path {resolved_proj} cannot be the home directory {home}; use the global scope instead."
        )


def default_manifest(tools: list[str] | None = None) -> Manifest:
    """Create a default v1 Manifest."""
    selected = list(SUPPORTED_TOOLS) if tools is None else list(tools)
    return Manifest(
        version=MANIFEST_VERSION,
        tools=selected,
        global_config=GlobalConfig(),
        projects={},
    )


def _validate_tools(raw_tools: Any) -> list[str]:
    if not isinstance(raw_tools, list) or not raw_tools:
        raise ManifestError("'tools' must be a non-empty list.")
    validated: list[str] = []
    seen: set[str] = set()
    for item in raw_tools:
        if not isinstance(item, str) or item not in SUPPORTED_TOOLS:
            raise ManifestError(
                f"Unsupported tool {item!r}; supported tools: {', '.join(SUPPORTED_TOOLS)}."
            )
        if item not in seen:
            seen.add(item)
            validated.append(item)
    return validated


def _require_str_field(obj: dict[str, Any], key: str, context: str) -> str:
    val = obj.get(key)
    if not isinstance(val, str) or not val.strip():
        raise ManifestError(f"Missing or invalid string field '{key}' in {context}.")
    return val


def parse_manifest(data: Any, vault_dir: Path) -> Manifest:
    """Validate and parse raw JSON dict into a Manifest."""
    if not isinstance(data, dict):
        raise ManifestError("manifest.json root must be a JSON object.")

    version = data.get("version")
    if not isinstance(version, int) or isinstance(version, bool) or version != MANIFEST_VERSION:
        raise ManifestError(f"Unsupported manifest version {version!r}; expected {MANIFEST_VERSION}.")

    tools = _validate_tools(data.get("tools", list(SUPPORTED_TOOLS)))

    raw_global = data.get("global")
    if not isinstance(raw_global, dict):
        raise ManifestError("'global' section must be a JSON object.")
    global_cfg = GlobalConfig(
        rules=_require_str_field(raw_global, "rules", "global"),
        skills_dir=_require_str_field(raw_global, "skills_dir", "global"),
        agents_dir=_require_str_field(raw_global, "agents_dir", "global"),
    )
    resolve_vault_subpath(vault_dir, global_cfg.rules, "global.rules")
    resolve_vault_subpath(vault_dir, global_cfg.skills_dir, "global.skills_dir")
    resolve_vault_subpath(vault_dir, global_cfg.agents_dir, "global.agents_dir")

    raw_projects = data.get("projects", {})
    if not isinstance(raw_projects, dict):
        raise ManifestError("'projects' section must be a JSON object.")

    projects: dict[str, ProjectConfig] = {}
    for pid, raw_proj in raw_projects.items():
        validate_project_id(pid)
        if not isinstance(raw_proj, dict):
            raise ManifestError(f"Project entry '{pid}' must be a JSON object.")
        proj = ProjectConfig(
            project_id=pid,
            path=_require_str_field(raw_proj, "path", f"projects.{pid}"),
            rules=_require_str_field(raw_proj, "rules", f"projects.{pid}"),
            skills_dir=_require_str_field(raw_proj, "skills_dir", f"projects.{pid}"),
            agents_dir=_require_str_field(raw_proj, "agents_dir", f"projects.{pid}"),
        )
        resolve_vault_subpath(vault_dir, proj.rules, f"projects.{pid}.rules")
        resolve_vault_subpath(vault_dir, proj.skills_dir, f"projects.{pid}.skills_dir")
        resolve_vault_subpath(vault_dir, proj.agents_dir, f"projects.{pid}.agents_dir")
        resolved_proj = proj.resolved_path()
        validate_project_target_path(resolved_proj, vault_dir)
        projects[pid] = proj

    return Manifest(
        version=version,
        tools=tools,
        global_config=global_cfg,
        projects=projects,
    )


def manifest_to_dict(manifest: Manifest) -> dict[str, Any]:
    """Serialize a Manifest back to a plain JSON-serializable dict."""
    return {
        "version": manifest.version,
        "tools": list(manifest.tools),
        "global": {
            "rules": manifest.global_config.rules,
            "skills_dir": manifest.global_config.skills_dir,
            "agents_dir": manifest.global_config.agents_dir,
        },
        "projects": {
            pid: {
                "path": proj.path,
                "rules": proj.rules,
                "skills_dir": proj.skills_dir,
                "agents_dir": proj.agents_dir,
            }
            for pid, proj in manifest.projects.items()
        },
    }


def load_manifest(vault_dir: Path) -> Manifest:
    """Load and validate manifest.json from vault_dir."""
    manifest_path = vault_dir / MANIFEST_FILENAME
    if not manifest_path.exists():
        raise ManifestError(
            f"Manifest not found at {manifest_path}. Run 'onerules init' first."
        )
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ManifestError(f"Failed to read {manifest_path}: {exc}") from exc
    return parse_manifest(raw, vault_dir)


def save_manifest(vault_dir: Path, manifest: Manifest) -> None:
    """Validate and atomically write manifest.json into vault_dir."""
    payload = manifest_to_dict(manifest)
    parse_manifest(payload, vault_dir)
    vault_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = vault_dir / MANIFEST_FILENAME
    encoded = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    _atomic_write_text(manifest_path, encoded)


def _atomic_write_text(target: Path, text: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
