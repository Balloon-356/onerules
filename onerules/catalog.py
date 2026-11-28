"""Visual Markdown assembly catalog generator (~/.onerules/SKILLS.md)."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from onerules.agents_codec import extract_frontmatter_description
from onerules.manifest import AssetMount, Manifest, resolve_vault_subpath
from onerules.paths import IGNORED_SKILL_NAMES

CATALOG_FILENAME = "SKILLS.md"
_MAX_DESC_LEN = 80
_GLOBAL_TOOL_SKILL_PATHS = {
    "claude": "~/.claude/skills/",
    "codex": "~/.codex/skills/",
    "antigravity": "~/.gemini/config/skills/",
}


def _is_safe_vault_path(vault_root: Path, path: Path) -> bool:
    if path.is_symlink() and not path.exists():
        return False
    try:
        resolved = path.resolve()
    except OSError:
        return False
    return resolved != vault_root and resolved.is_relative_to(vault_root)


def _read_skill_description(skill_dir: Path, vault_root: Path) -> str:
    skill_md = skill_dir / "SKILL.md"
    if not _is_safe_vault_path(vault_root, skill_md) or not skill_md.is_file():
        return ""
    try:
        text = skill_md.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""
    return extract_frontmatter_description(text)


def _format_table_desc(desc: str) -> str:
    if not desc:
        return "—"
    cleaned = desc.replace("|", "\\|")
    if len(cleaned) > _MAX_DESC_LEN:
        return cleaned[: _MAX_DESC_LEN - 3].rstrip() + "..."
    return cleaned


def _scan_local_skills(vault_dir: Path, skills_dir_rel: str | None) -> dict[str, str]:
    if skills_dir_rel is None:
        return {}
    vault_root = vault_dir.resolve()
    skills_dir = resolve_vault_subpath(vault_dir, skills_dir_rel, "skills_dir")
    if not _is_safe_vault_path(vault_root, skills_dir) or not skills_dir.is_dir():
        return {}
    found: dict[str, str] = {}
    for entry in sorted(skills_dir.iterdir(), key=lambda p: p.name):
        if entry.name.startswith(".") or entry.name in IGNORED_SKILL_NAMES:
            continue
        if not _is_safe_vault_path(vault_root, entry) or not entry.is_dir():
            continue
        found[entry.name] = _read_skill_description(entry, vault_root)
    return found


def render_skills_catalog(vault_dir: Path, manifest: Manifest) -> str:
    """Render a Markdown overview of the unified skill library and per-scope mounts."""
    vault_root = vault_dir.resolve()
    lib_dir = resolve_vault_subpath(vault_dir, manifest.skills_library, "skills_library")

    scope_names: list[str] = ["global", *sorted(manifest.projects)]
    scope_mounts: dict[str, list[AssetMount]] = {
        "global": list(manifest.global_config.skills),
        **{pid: list(manifest.projects[pid].skills) for pid in sorted(manifest.projects)},
    }
    global_path_label = (
        " · ".join(
            _GLOBAL_TOOL_SKILL_PATHS[t]
            for t in manifest.tools
            if t in _GLOBAL_TOOL_SKILL_PATHS
        )
        or "global"
    )
    scope_paths: dict[str, str] = {
        "global": global_path_label,
        **{pid: manifest.projects[pid].path for pid in sorted(manifest.projects)},
    }
    scope_locals: dict[str, dict[str, str]] = {
        "global": _scan_local_skills(vault_dir, manifest.global_config.skills_dir),
        **{
            pid: _scan_local_skills(vault_dir, manifest.projects[pid].skills_dir)
            for pid in sorted(manifest.projects)
        },
    }

    mounted_sources: set[str] = set()
    for mounts in scope_mounts.values():
        for m in mounts:
            mounted_sources.add(m.source)

    library_skills: dict[str, str] = {}
    if _is_safe_vault_path(vault_root, lib_dir) and lib_dir.is_dir():
        for entry in sorted(lib_dir.iterdir(), key=lambda p: p.name):
            if entry.name.startswith(".") or entry.name in IGNORED_SKILL_NAMES:
                continue
            if not _is_safe_vault_path(vault_root, entry) or not entry.is_dir():
                continue
            skill_md = entry / "SKILL.md"
            has_skill_md = _is_safe_vault_path(vault_root, skill_md) and skill_md.is_file()
            if not has_skill_md and entry.name not in mounted_sources:
                continue
            library_skills[entry.name] = _read_skill_description(entry, vault_root)

    # Include any mounted source name missing on disk so matrix stays complete
    for src_name in sorted(mounted_sources):
        if src_name not in library_skills:
            library_skills[src_name] = ""

    local_only_skills: dict[str, str] = {}
    for sname in scope_names:
        for local_name, desc in scope_locals[sname].items():
            if local_name not in library_skills and local_name not in local_only_skills:
                local_only_skills[local_name] = desc

    total_lib = len(library_skills)
    mounted_count = sum(1 for name in library_skills if name in mounted_sources)
    unmounted_names = [name for name in sorted(library_skills) if name not in mounted_sources]

    lines: list[str] = [
        "# Skills 装配总览（onerules）",
        "",
        f"> 统一库 Skill 总数：**{total_lib}** ｜ "
        f"已装配：**{mounted_count}** ｜ "
        f"未装配（备用）：**{len(unmounted_names)}** ｜ "
        f"纳管作用域数：**{len(scope_names)}**",
        "",
        "## 装配矩阵",
        "",
    ]

    if not library_skills and not local_only_skills:
        lines.append("*当前真源中暂无 Skills。*")
        lines.append("")
    else:
        header = "| Skill | 简介 | " + " | ".join(scope_names) + " |"
        sep = "| :--- | :--- | " + " | ".join(":---:" for _ in scope_names) + " |"
        lines.append(header)
        lines.append(sep)

        for skill_name in sorted(library_skills):
            desc = _format_table_desc(library_skills[skill_name])
            cells: list[str] = []
            for sname in scope_names:
                matches = [m for m in scope_mounts[sname] if m.source == skill_name]
                if matches:
                    rendered = [
                        f"✅ (`-> {m.target_name}`)" if m.is_aliased else "✅"
                        for m in matches
                    ]
                    cells.append(", ".join(rendered))
                elif skill_name in scope_locals[sname]:
                    cells.append("🔹 (local)")
                else:
                    cells.append("—")
            lines.append(f"| `{skill_name}` | {desc} | " + " | ".join(cells) + " |")

        for local_name in sorted(local_only_skills):
            desc = _format_table_desc(local_only_skills[local_name])
            cells = [
                "🔹 (local)" if local_name in scope_locals[sname] else "—"
                for sname in scope_names
            ]
            lines.append(f"| `{local_name}` | {desc} | " + " | ".join(cells) + " |")

        lines.append("")

    lines.extend(["## 各目录实际装配清单", ""])
    for sname in scope_names:
        lines.append(f"### `{sname}` (`{scope_paths[sname]}`)")
        entries: list[str] = []
        for m in scope_mounts[sname]:
            if m.is_aliased:
                entries.append(f"- `{m.source}` -> `{m.target_name}`")
            else:
                entries.append(f"- `{m.source}`")
        for local_name in sorted(scope_locals[sname]):
            entries.append(f"- `{local_name}` *(local)*")
        if entries:
            lines.extend(entries)
        else:
            lines.append("- 无")
        lines.append("")

    lines.extend(["## 未装配（备用）Skills", ""])
    if unmounted_names:
        for name in unmounted_names:
            desc = library_skills[name]
            if desc:
                lines.append(f"- `{name}`：{desc}")
            else:
                lines.append(f"- `{name}`")
    else:
        lines.append("无")
    lines.append("")

    return "\n".join(lines)


def write_skills_catalog(
    vault_dir: Path, manifest: Manifest, output_path: Path | None = None
) -> Path:
    """Atomically write the rendered SKILLS.md catalog to output_path or vault/SKILLS.md."""
    target = output_path if output_path is not None else (vault_dir / CATALOG_FILENAME)
    if target.is_dir():
        raise ValueError(f"Catalog output path is a directory: {target}")
    content = render_skills_catalog(vault_dir, manifest)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return target
