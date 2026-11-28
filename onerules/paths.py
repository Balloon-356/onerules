"""Vault resolution and per-tool target path mappings."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable

SUPPORTED_TOOLS: tuple[str, ...] = ("claude", "codex", "antigravity")
IGNORED_SKILL_NAMES: frozenset[str] = frozenset({".DS_Store", "__pycache__"})


def home_dir() -> Path:
    """Return the current user's home directory dynamically."""
    return Path.home().resolve()


def resolve_vault_dir(vault: str | Path | None = None) -> Path:
    """Resolve the onerules vault directory from flag, ONERULES_HOME, or ~/.onerules."""
    if vault is not None:
        raw = str(vault)
        if not raw.strip():
            raise ValueError("Vault path must not be empty.")
    else:
        env_val = os.environ.get("ONERULES_HOME")
        raw = env_val if (env_val is not None and env_val.strip()) else str(Path.home() / ".onerules")
    return Path(raw).expanduser().resolve()


def expand_user_path(raw: str | Path) -> Path:
    """Expand ~ and resolve an external filesystem path."""
    return Path(raw).expanduser().resolve()


def compact_home_path(path: Path) -> str:
    """Represent a path relative to ~ when under the user's home directory."""
    resolved = path.resolve()
    home = home_dir()
    if resolved == home:
        return "~"
    if resolved.is_relative_to(home):
        return f"~/{resolved.relative_to(home).as_posix()}"
    return str(resolved)


def is_ignored_skill_entry(rel_path: Path) -> bool:
    """Return True if a relative path inside a skill directory should be skipped."""
    for part in rel_path.parts:
        if part in IGNORED_SKILL_NAMES:
            return True
    return rel_path.name.endswith(".pyc")


def global_rule_target(tool: str) -> Path:
    """Return the global rules destination file for a tool."""
    home = home_dir()
    mapping = {
        "claude": home / ".claude" / "CLAUDE.md",
        "codex": home / ".codex" / "AGENTS.md",
        "antigravity": home / ".gemini" / "AGENTS.md",
    }
    if tool not in mapping:
        raise ValueError(f"Unsupported tool: {tool}")
    return mapping[tool]


def global_skills_root(tool: str) -> Path:
    """Return the global skills root directory for a tool."""
    home = home_dir()
    mapping = {
        "claude": home / ".claude" / "skills",
        "codex": home / ".codex" / "skills",
        "antigravity": home / ".gemini" / "config" / "skills",
    }
    if tool not in mapping:
        raise ValueError(f"Unsupported tool: {tool}")
    return mapping[tool]


def global_skill_target(tool: str, skill_name: str) -> Path:
    """Return the global skill directory destination for a tool."""
    return global_skills_root(tool) / skill_name


def global_agents_root(tool: str) -> Path:
    """Return the global agents root directory for a tool."""
    home = home_dir()
    mapping = {
        "claude": home / ".claude" / "agents",
        "codex": home / ".codex" / "agents",
        "antigravity": home / ".gemini" / "config" / "agents",
    }
    if tool not in mapping:
        raise ValueError(f"Unsupported tool: {tool}")
    return mapping[tool]


def global_agent_target(tool: str, agent_stem: str) -> Path:
    """Return the global agent destination file for a tool."""
    ext = ".toml" if tool == "codex" else ".md"
    return global_agents_root(tool) / f"{agent_stem}{ext}"


def project_rule_target(tool: str, project_path: Path) -> Path:
    """Return the project rules destination file for a tool."""
    mapping = {
        "claude": project_path / "CLAUDE.md",
        "codex": project_path / "AGENTS.md",
        "antigravity": project_path / "AGENTS.md",
    }
    if tool not in mapping:
        raise ValueError(f"Unsupported tool: {tool}")
    return mapping[tool]


def project_skills_root(tool: str, project_path: Path) -> Path:
    """Return the project skills root directory for a tool."""
    mapping = {
        "claude": project_path / ".claude" / "skills",
        "codex": project_path / ".agents" / "skills",
        "antigravity": project_path / ".agents" / "skills",
    }
    if tool not in mapping:
        raise ValueError(f"Unsupported tool: {tool}")
    return mapping[tool]


def project_skill_target(tool: str, project_path: Path, skill_name: str) -> Path:
    """Return the project skill directory destination for a tool."""
    return project_skills_root(tool, project_path) / skill_name


def project_agents_root(tool: str, project_path: Path) -> Path:
    """Return the project agents root directory for a tool."""
    mapping = {
        "claude": project_path / ".claude" / "agents",
        "codex": project_path / ".codex" / "agents",
        "antigravity": project_path / ".agents" / "agents",
    }
    if tool not in mapping:
        raise ValueError(f"Unsupported tool: {tool}")
    return mapping[tool]


def project_agent_target(tool: str, project_path: Path, agent_stem: str) -> Path:
    """Return the project agent destination file for a tool."""
    ext = ".toml" if tool == "codex" else ".md"
    return project_agents_root(tool, project_path) / f"{agent_stem}{ext}"


def protected_parent_roots(project_paths: Iterable[Path] = ()) -> set[Path]:
    """Return root directories that must never be deleted when pruning empty parents."""
    home = home_dir()
    roots: set[Path] = {
        home,
        home / ".claude",
        home / ".codex",
        home / ".gemini",
        home / ".gemini" / "config",
        home / ".agents",
    }
    for tool in SUPPORTED_TOOLS:
        roots.add(global_skills_root(tool))
        roots.add(global_agents_root(tool))

    for raw_proj in project_paths:
        proj = raw_proj.resolve()
        roots.add(proj)
        roots.add(proj / ".claude")
        roots.add(proj / ".codex")
        roots.add(proj / ".agents")
        for tool in SUPPORTED_TOOLS:
            roots.add(project_skills_root(tool, proj))
            roots.add(project_agents_root(tool, proj))
    return roots
