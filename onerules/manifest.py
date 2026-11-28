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
ASSET_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class ManifestError(Exception):
    """Raised when manifest.json is missing, malformed, or fails validation."""


@dataclass
class AssetMount:
    source: str
    target_name: str

    @property
    def is_aliased(self) -> bool:
        return self.source != self.target_name

    def to_json(self) -> str | dict[str, str]:
        if not self.is_aliased:
            return self.source
        return {"source": self.source, "as": self.target_name}


@dataclass
class GlobalConfig:
    rules: str | None = "global/AGENTS.md"
    skills_dir: str | None = "global/skills"
    agents_dir: str | None = "global/agents"
    skills: list[AssetMount] = field(default_factory=list)
    agents: list[AssetMount] = field(default_factory=list)


@dataclass
class ProjectConfig:
    project_id: str
    path: str
    rules: str | None = None
    skills_dir: str | None = None
    agents_dir: str | None = None
    skills: list[AssetMount] = field(default_factory=list)
    agents: list[AssetMount] = field(default_factory=list)

    def resolved_path(self) -> Path:
        """Return the expanded, resolved target project directory."""
        return expand_user_path(self.path)


@dataclass
class Manifest:
    version: int = MANIFEST_VERSION
    tools: list[str] = field(default_factory=lambda: list(SUPPORTED_TOOLS))
    skills_library: str = "skills"
    agents_library: str = "agents"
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


def validate_asset_name(name: str, label: str = "asset name") -> str:
    """Validate a skill or agent name/alias."""
    if not isinstance(name, str) or not name or not ASSET_NAME_RE.match(name):
        raise ManifestError(
            f"Invalid {label} {name!r}: must match [A-Za-z0-9][A-Za-z0-9._-]*."
        )
    return name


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
        skills_library="skills",
        agents_library="agents",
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


def _optional_str_field(obj: dict[str, Any], key: str, context: str) -> str | None:
    if key not in obj or obj[key] is None:
        return None
    val = obj[key]
    if not isinstance(val, str) or not val.strip():
        raise ManifestError(f"Invalid string field '{key}' in {context}: must be non-empty or null.")
    return val


def _parse_mounts(raw_list: Any, context: str, kind: str) -> list[AssetMount]:
    if raw_list is None:
        return []
    if not isinstance(raw_list, list):
        raise ManifestError(f"'{kind}' in {context} must be a list.")

    mounts: list[AssetMount] = []
    seen_targets: set[str] = set()

    for idx, entry in enumerate(raw_list):
        item_ctx = f"{context}.{kind}[{idx}]"
        if isinstance(entry, str):
            name = validate_asset_name(entry, item_ctx)
            mount = AssetMount(source=name, target_name=name)
        elif isinstance(entry, dict):
            unknown_keys = set(entry.keys()) - {"source", "as"}
            if unknown_keys:
                raise ManifestError(
                    f"Unknown key(s) {sorted(unknown_keys)} in {item_ctx}; allowed: 'source', 'as'."
                )
            if "source" not in entry:
                raise ManifestError(f"Missing 'source' in {item_ctx}.")
            if "as" not in entry:
                raise ManifestError(f"Missing 'as' in {item_ctx}.")
            src = validate_asset_name(entry["source"], f"{item_ctx}.source")
            alias = validate_asset_name(entry["as"], f"{item_ctx}.as")
            mount = AssetMount(source=src, target_name=alias)
        else:
            raise ManifestError(
                f"Invalid entry in {item_ctx}: expected string or {{\"source\": ..., \"as\": ...}}."
            )

        if mount.target_name in seen_targets:
            raise ManifestError(
                f"Duplicate target name '{mount.target_name}' in {context}.{kind}."
            )
        seen_targets.add(mount.target_name)
        mounts.append(mount)

    return mounts


def parse_manifest(data: Any, vault_dir: Path) -> Manifest:
    """Validate and parse raw JSON dict into a Manifest."""
    if not isinstance(data, dict):
        raise ManifestError("manifest.json root must be a JSON object.")

    version = data.get("version")
    if not isinstance(version, int) or isinstance(version, bool) or version != MANIFEST_VERSION:
        raise ManifestError(f"Unsupported manifest version {version!r}; expected {MANIFEST_VERSION}.")

    tools = _validate_tools(data.get("tools", list(SUPPORTED_TOOLS)))

    skills_library = data.get("skills_library", "skills")
    if not isinstance(skills_library, str) or not skills_library.strip():
        raise ManifestError("'skills_library' must be a non-empty relative path string.")
    resolve_vault_subpath(vault_dir, skills_library, "skills_library")

    agents_library = data.get("agents_library", "agents")
    if not isinstance(agents_library, str) or not agents_library.strip():
        raise ManifestError("'agents_library' must be a non-empty relative path string.")
    resolve_vault_subpath(vault_dir, agents_library, "agents_library")

    raw_global = data.get("global")
    if not isinstance(raw_global, dict):
        raise ManifestError("'global' section must be a JSON object.")
    global_cfg = GlobalConfig(
        rules=_optional_str_field(raw_global, "rules", "global"),
        skills_dir=_optional_str_field(raw_global, "skills_dir", "global"),
        agents_dir=_optional_str_field(raw_global, "agents_dir", "global"),
        skills=_parse_mounts(raw_global.get("skills"), "global", "skills"),
        agents=_parse_mounts(raw_global.get("agents"), "global", "agents"),
    )
    if global_cfg.rules is not None:
        resolve_vault_subpath(vault_dir, global_cfg.rules, "global.rules")
    if global_cfg.skills_dir is not None:
        resolve_vault_subpath(vault_dir, global_cfg.skills_dir, "global.skills_dir")
    if global_cfg.agents_dir is not None:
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
            rules=_optional_str_field(raw_proj, "rules", f"projects.{pid}"),
            skills_dir=_optional_str_field(raw_proj, "skills_dir", f"projects.{pid}"),
            agents_dir=_optional_str_field(raw_proj, "agents_dir", f"projects.{pid}"),
            skills=_parse_mounts(raw_proj.get("skills"), f"projects.{pid}", "skills"),
            agents=_parse_mounts(raw_proj.get("agents"), f"projects.{pid}", "agents"),
        )
        if proj.rules is not None:
            resolve_vault_subpath(vault_dir, proj.rules, f"projects.{pid}.rules")
        if proj.skills_dir is not None:
            resolve_vault_subpath(vault_dir, proj.skills_dir, f"projects.{pid}.skills_dir")
        if proj.agents_dir is not None:
            resolve_vault_subpath(vault_dir, proj.agents_dir, f"projects.{pid}.agents_dir")
        resolved_proj = proj.resolved_path()
        validate_project_target_path(resolved_proj, vault_dir)
        projects[pid] = proj

    return Manifest(
        version=version,
        tools=tools,
        skills_library=skills_library,
        agents_library=agents_library,
        global_config=global_cfg,
        projects=projects,
    )


def _scope_to_dict(
    rules: str | None,
    skills_dir: str | None,
    agents_dir: str | None,
    skills: list[AssetMount],
    agents: list[AssetMount],
    path: str | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if path is not None:
        out["path"] = path
    if rules is not None:
        out["rules"] = rules
    if skills_dir is not None:
        out["skills_dir"] = skills_dir
    if agents_dir is not None:
        out["agents_dir"] = agents_dir
    if skills:
        out["skills"] = [m.to_json() for m in skills]
    if agents:
        out["agents"] = [m.to_json() for m in agents]
    return out


def manifest_to_dict(manifest: Manifest) -> dict[str, Any]:
    """Serialize a Manifest back to a plain JSON-serializable dict."""
    return {
        "version": manifest.version,
        "tools": list(manifest.tools),
        "skills_library": manifest.skills_library,
        "agents_library": manifest.agents_library,
        "global": _scope_to_dict(
            rules=manifest.global_config.rules,
            skills_dir=manifest.global_config.skills_dir,
            agents_dir=manifest.global_config.agents_dir,
            skills=manifest.global_config.skills,
            agents=manifest.global_config.agents,
        ),
        "projects": {
            pid: _scope_to_dict(
                path=proj.path,
                rules=proj.rules,
                skills_dir=proj.skills_dir,
                agents_dir=proj.agents_dir,
                skills=proj.skills,
                agents=proj.agents,
            )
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
