"""Visual Markdown assembly catalog (SKILLS.md) and offline HTML Asset Dashboard (DASHBOARD.html)."""

from __future__ import annotations

import html
import json
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from onerules import __version__
from onerules.agents_codec import (
    AgentCodecError,
    extract_frontmatter_description,
    parse_agent_markdown,
)
from onerules.manifest import AssetMount, Manifest, resolve_vault_subpath
from onerules.paths import IGNORED_SKILL_NAMES, is_ignored_skill_entry

CATALOG_FILENAME = "SKILLS.md"
DASHBOARD_FILENAME = "DASHBOARD.html"
_MAX_DESC_LEN = 80
_GLOBAL_TOOL_SKILL_PATHS = {
    "claude": "~/.claude/skills/",
    "codex": "~/.codex/skills/",
    "antigravity": "~/.gemini/config/skills/",
}
_TOOL_DISPLAY_NAMES = {
    "claude": "Claude Code",
    "codex": "Codex CLI",
    "antigravity": "Antigravity",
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


def _read_skill_details(skill_dir: Path, vault_root: Path) -> tuple[str, str, int]:
    """Return (summary_one_line, full_description, safe_file_count)."""
    skill_md = skill_dir / "SKILL.md"
    full_desc = ""
    if _is_safe_vault_path(vault_root, skill_md) and skill_md.is_file():
        try:
            text = skill_md.read_text(encoding="utf-8")
            spec = parse_agent_markdown(text, fallback_name=skill_dir.name)
            full_desc = spec.description.strip()
        except (OSError, UnicodeDecodeError, AgentCodecError):
            full_desc = ""

    summary = " ".join(full_desc.split())
    file_count = 0
    if _is_safe_vault_path(vault_root, skill_dir) and skill_dir.is_dir():
        for dirpath, dirnames, filenames in os.walk(skill_dir, followlinks=False):
            dirnames[:] = sorted(d for d in dirnames if d not in IGNORED_SKILL_NAMES)
            for fname in sorted(filenames):
                fpath = Path(dirpath) / fname
                rel = fpath.relative_to(skill_dir)
                if is_ignored_skill_entry(rel):
                    continue
                if _is_safe_vault_path(vault_root, fpath) and fpath.is_file():
                    file_count += 1
    return summary, full_desc, file_count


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


def _atomic_write_text_file(target: Path, content: str) -> Path:
    if target.is_dir():
        raise ValueError(f"Catalog output path is a directory: {target}")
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


def write_skills_catalog(
    vault_dir: Path, manifest: Manifest, output_path: Path | None = None
) -> Path:
    """Atomically write the rendered SKILLS.md catalog to output_path or vault/SKILLS.md."""
    target = output_path if output_path is not None else (vault_dir / CATALOG_FILENAME)
    if target.is_dir():
        raise ValueError(f"Catalog output path is a directory: {target}")
    content = render_skills_catalog(vault_dir, manifest)
    return _atomic_write_text_file(target, content)


def _read_safe_rule_info(vault_dir: Path, vault_root: Path, rel_path: str | None, label: str) -> dict[str, Any]:
    if rel_path is None:
        return {"rel": None, "exists": False, "bytes": 0, "text": "", "unsafe_symlink": False}
    rule_path = resolve_vault_subpath(vault_dir, rel_path, label)
    if not _is_safe_vault_path(vault_root, rule_path):
        is_unsafe = rule_path.is_symlink() or rule_path.exists()
        return {"rel": rel_path, "exists": False, "bytes": 0, "text": "", "unsafe_symlink": is_unsafe}
    if not rule_path.is_file():
        return {"rel": rel_path, "exists": False, "bytes": 0, "text": "", "unsafe_symlink": False}
    try:
        raw_bytes = rule_path.read_bytes()
        text = raw_bytes.decode("utf-8", errors="replace")
    except OSError:
        return {"rel": rel_path, "exists": False, "bytes": 0, "text": "", "unsafe_symlink": False}
    return {
        "rel": rel_path,
        "exists": True,
        "bytes": len(raw_bytes),
        "text": text,
        "unsafe_symlink": False,
    }


def _read_safe_agent_info(agent_path: Path, vault_root: Path) -> dict[str, Any] | None:
    if not _is_safe_vault_path(vault_root, agent_path) or not agent_path.is_file():
        return None
    try:
        text = agent_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return {
            "stem": agent_path.stem,
            "display_name": agent_path.stem,
            "description": "",
            "codex_model": None,
            "codex_reasoning": None,
        }
    try:
        spec = parse_agent_markdown(text, fallback_name=agent_path.stem)
        return {
            "stem": agent_path.stem,
            "display_name": spec.name,
            "description": spec.description.strip(),
            "codex_model": spec.model,
            "codex_reasoning": spec.model_reasoning_effort,
        }
    except AgentCodecError:
        return {
            "stem": agent_path.stem,
            "display_name": agent_path.stem,
            "description": "",
            "codex_model": None,
            "codex_reasoning": None,
        }


def _scan_local_agent_infos(
    vault_dir: Path, vault_root: Path, agents_dir_rel: str | None
) -> dict[str, dict[str, Any]]:
    if agents_dir_rel is None:
        return {}
    agents_dir = resolve_vault_subpath(vault_dir, agents_dir_rel, "agents_dir")
    if not _is_safe_vault_path(vault_root, agents_dir) or not agents_dir.is_dir():
        return {}
    found: dict[str, dict[str, Any]] = {}
    for entry in sorted(agents_dir.glob("*.md"), key=lambda p: p.name):
        info = _read_safe_agent_info(entry, vault_root)
        if info is not None:
            found[entry.stem] = info
    return found


def _collect_dashboard_data(vault_dir: Path, manifest: Manifest) -> dict[str, Any]:
    # Lazy import avoids circular dependency: syncer -> catalog -> checker -> syncer.
    from onerules.checker import (
        ANTIGRAVITY_RULE_MAX_BYTES,
        CODEX_DOC_MAX_BYTES,
        check_status,
        find_git_root,
    )

    vault_root = vault_dir.resolve()
    report = check_status(vault_dir, manifest)
    sync_by_scope = {
        sc.scope: {
            "up_to_date": sc.up_to_date,
            "pending_update": sc.pending_update,
            "missing": sc.missing,
            "drift": sc.drift,
        }
        for sc in report.scopes
    }

    sorted_pids = sorted(manifest.projects)
    scope_names: list[str] = ["global", *sorted_pids]

    # Rule info and Codex ancestor chains
    global_rule = _read_safe_rule_info(
        vault_dir, vault_root, manifest.global_config.rules, "global.rules"
    )
    proj_rules: dict[str, dict[str, Any]] = {}
    proj_paths: dict[str, Path] = {}
    proj_git_roots: dict[str, Path | None] = {}
    for pid in sorted_pids:
        proj = manifest.projects[pid]
        p_path = proj.resolved_path()
        proj_paths[pid] = p_path
        proj_git_roots[pid] = find_git_root(p_path) if p_path.exists() else None
        proj_rules[pid] = _read_safe_rule_info(
            vault_dir, vault_root, proj.rules, f"projects.{pid}.rules"
        )

    # Skills inventory (library + local)
    skills_lib_dir = resolve_vault_subpath(
        vault_dir, manifest.skills_library, "skills_library"
    )
    scope_skill_mounts: dict[str, list[AssetMount]] = {
        "global": list(manifest.global_config.skills),
        **{pid: list(manifest.projects[pid].skills) for pid in sorted_pids},
    }
    mounted_skill_sources = {
        m.source for mounts in scope_skill_mounts.values() for m in mounts
    }

    library_skills: dict[str, tuple[str, str, int]] = {}
    if _is_safe_vault_path(vault_root, skills_lib_dir) and skills_lib_dir.is_dir():
        for entry in sorted(skills_lib_dir.iterdir(), key=lambda p: p.name):
            if entry.name.startswith(".") or entry.name in IGNORED_SKILL_NAMES:
                continue
            if not _is_safe_vault_path(vault_root, entry) or not entry.is_dir():
                continue
            skill_md = entry / "SKILL.md"
            has_skill_md = _is_safe_vault_path(vault_root, skill_md) and skill_md.is_file()
            if not has_skill_md and entry.name not in mounted_skill_sources:
                continue
            library_skills[entry.name] = _read_skill_details(entry, vault_root)

    for src_name in sorted(mounted_skill_sources):
        if src_name not in library_skills:
            library_skills[src_name] = ("", "", 0)

    local_skill_details: dict[str, dict[str, tuple[str, str, int]]] = {}
    for sname in scope_names:
        rel_dir = (
            manifest.global_config.skills_dir
            if sname == "global"
            else manifest.projects[sname].skills_dir
        )
        local_map: dict[str, tuple[str, str, int]] = {}
        if rel_dir is not None:
            sdir = resolve_vault_subpath(vault_dir, rel_dir, f"{sname}.skills_dir")
            if _is_safe_vault_path(vault_root, sdir) and sdir.is_dir():
                for entry in sorted(sdir.iterdir(), key=lambda p: p.name):
                    if entry.name.startswith(".") or entry.name in IGNORED_SKILL_NAMES:
                        continue
                    if not _is_safe_vault_path(vault_root, entry) or not entry.is_dir():
                        continue
                    local_map[entry.name] = _read_skill_details(entry, vault_root)
        local_skill_details[sname] = local_map

    skills_rows: list[dict[str, Any]] = []
    for skill_name in sorted(library_skills):
        summary, full_desc, file_count = library_skills[skill_name]
        cells: dict[str, list[dict[str, Any]]] = {}
        mounted_in: list[dict[str, str]] = []
        for sname in scope_names:
            cell_items: list[dict[str, Any]] = []
            for m in scope_skill_mounts[sname]:
                if m.source == skill_name:
                    cell_items.append(
                        {"type": "mount", "target_name": m.target_name, "aliased": m.is_aliased}
                    )
                    mounted_in.append(
                        {"scope": sname, "target_name": m.target_name, "origin": "library"}
                    )
            if not cell_items and skill_name in local_skill_details[sname]:
                cell_items.append({"type": "local", "target_name": skill_name, "aliased": False})
                mounted_in.append(
                    {"scope": sname, "target_name": skill_name, "origin": "local"}
                )
            cells[sname] = cell_items
        skills_rows.append(
            {
                "name": skill_name,
                "origin": "library",
                "summary": summary,
                "description": full_desc,
                "file_count": file_count,
                "mounted": bool(mounted_in),
                "mounted_in": mounted_in,
                "cells": cells,
            }
        )

    local_only_names = sorted(
        {
            local_name
            for sname in scope_names
            for local_name in local_skill_details[sname]
            if local_name not in library_skills
        }
    )
    for local_name in local_only_names:
        summary = ""
        full_desc = ""
        file_count = 0
        cells = {}
        mounted_in = []
        for sname in scope_names:
            if local_name in local_skill_details[sname]:
                s, d, fc = local_skill_details[sname][local_name]
                if not summary and (s or d or fc):
                    summary, full_desc, file_count = s, d, fc
                cells[sname] = [{"type": "local", "target_name": local_name, "aliased": False}]
                mounted_in.append(
                    {"scope": sname, "target_name": local_name, "origin": "local"}
                )
            else:
                cells[sname] = []
        skills_rows.append(
            {
                "name": local_name,
                "origin": "local",
                "summary": summary,
                "description": full_desc,
                "file_count": file_count,
                "mounted": True,
                "mounted_in": mounted_in,
                "cells": cells,
            }
        )

    # Agents inventory (library + local)
    agents_lib_dir = resolve_vault_subpath(
        vault_dir, manifest.agents_library, "agents_library"
    )
    scope_agent_mounts: dict[str, list[AssetMount]] = {
        "global": list(manifest.global_config.agents),
        **{pid: list(manifest.projects[pid].agents) for pid in sorted_pids},
    }
    mounted_agent_sources = {
        m.source for mounts in scope_agent_mounts.values() for m in mounts
    }

    library_agents: dict[str, dict[str, Any]] = {}
    if _is_safe_vault_path(vault_root, agents_lib_dir) and agents_lib_dir.is_dir():
        for entry in sorted(agents_lib_dir.glob("*.md"), key=lambda p: p.name):
            info = _read_safe_agent_info(entry, vault_root)
            if info is not None:
                library_agents[entry.stem] = info

    for src_name in sorted(mounted_agent_sources):
        if src_name not in library_agents:
            library_agents[src_name] = {
                "stem": src_name,
                "display_name": src_name,
                "description": "",
                "codex_model": None,
                "codex_reasoning": None,
            }

    local_agents_by_scope = {
        "global": _scan_local_agent_infos(
            vault_dir, vault_root, manifest.global_config.agents_dir
        ),
        **{
            pid: _scan_local_agent_infos(
                vault_dir, vault_root, manifest.projects[pid].agents_dir
            )
            for pid in sorted_pids
        },
    }

    agents_rows: list[dict[str, Any]] = []
    for agent_stem in sorted(library_agents):
        info = library_agents[agent_stem]
        mounts_list: list[dict[str, Any]] = []
        for sname in scope_names:
            for m in scope_agent_mounts[sname]:
                if m.source == agent_stem:
                    mounts_list.append(
                        {
                            "scope": sname,
                            "target_name": m.target_name,
                            "aliased": m.is_aliased,
                            "origin": "library",
                        }
                    )
            if agent_stem in local_agents_by_scope[sname]:
                mounts_list.append(
                    {
                        "scope": sname,
                        "target_name": agent_stem,
                        "aliased": False,
                        "origin": "local",
                    }
                )
        agents_rows.append(
            {
                "id": agent_stem,
                "origin": "library",
                "display_name": info["display_name"],
                "description": info["description"],
                "codex_model": info["codex_model"],
                "codex_reasoning": info["codex_reasoning"],
                "mounts": mounts_list,
            }
        )

    local_only_agent_names = sorted(
        {
            stem
            for sname in scope_names
            for stem in local_agents_by_scope[sname]
            if stem not in library_agents
        }
    )
    for stem in local_only_agent_names:
        chosen_info: dict[str, Any] | None = None
        mounts_list = []
        for sname in scope_names:
            if stem in local_agents_by_scope[sname]:
                if chosen_info is None:
                    chosen_info = local_agents_by_scope[sname][stem]
                mounts_list.append(
                    {
                        "scope": sname,
                        "target_name": stem,
                        "aliased": False,
                        "origin": "local",
                    }
                )
        assert chosen_info is not None
        agents_rows.append(
            {
                "id": stem,
                "origin": "local",
                "display_name": chosen_info["display_name"],
                "description": chosen_info["description"],
                "codex_model": chosen_info["codex_model"],
                "codex_reasoning": chosen_info["codex_reasoning"],
                "mounts": mounts_list,
            }
        )

    # Scopes summary list
    global_path_label = (
        " · ".join(
            _GLOBAL_TOOL_SKILL_PATHS[t]
            for t in manifest.tools
            if t in _GLOBAL_TOOL_SKILL_PATHS
        )
        or "~/.claude/ · ~/.codex/ · ~/.gemini/"
    )
    scopes_data: list[dict[str, Any]] = []
    for sname in scope_names:
        if sname == "global":
            rule_info = dict(global_rule)
            codex_chain_bytes = global_rule["bytes"]
            codex_chain_label = "global"
            path_label = global_path_label
            s_mounts = scope_skill_mounts["global"]
            a_mounts = scope_agent_mounts["global"]
            local_skills = sorted(local_skill_details["global"])
            local_agents = sorted(local_agents_by_scope["global"])
        else:
            rule_info = dict(proj_rules[sname])
            p_path = proj_paths[sname]
            p_git = proj_git_roots[sname]
            ancestors: list[str] = []
            if p_git is not None:
                for other_id in sorted_pids:
                    if other_id == sname:
                        continue
                    other_path = proj_paths[other_id]
                    if (
                        p_path != other_path
                        and p_path.is_relative_to(other_path)
                        and proj_git_roots[other_id] == p_git
                    ):
                        ancestors.append(other_id)
            codex_chain_bytes = (
                global_rule["bytes"]
                + sum(proj_rules[anc]["bytes"] for anc in ancestors)
                + rule_info["bytes"]
            )
            codex_chain_label = " + ".join(["global", *ancestors, sname])
            path_label = manifest.projects[sname].path
            s_mounts = scope_skill_mounts[sname]
            a_mounts = scope_agent_mounts[sname]
            local_skills = sorted(local_skill_details[sname])
            local_agents = sorted(local_agents_by_scope[sname])

        rule_info["antigravity_limit"] = ANTIGRAVITY_RULE_MAX_BYTES
        rule_info["codex_chain_bytes"] = codex_chain_bytes
        rule_info["codex_limit"] = CODEX_DOC_MAX_BYTES
        rule_info["codex_chain_label"] = codex_chain_label

        skill_items = [
            {"source": m.source, "target_name": m.target_name, "aliased": m.is_aliased, "local": False}
            for m in s_mounts
        ] + [
            {"source": lname, "target_name": lname, "aliased": False, "local": True}
            for lname in local_skills
        ]
        agent_items = [
            {"source": m.source, "target_name": m.target_name, "aliased": m.is_aliased, "local": False}
            for m in a_mounts
        ] + [
            {"source": lname, "target_name": lname, "aliased": False, "local": True}
            for lname in local_agents
        ]

        scopes_data.append(
            {
                "id": sname,
                "label": "全局（global）" if sname == "global" else sname,
                "path": path_label,
                "sync": sync_by_scope.get(
                    sname,
                    {"up_to_date": 0, "pending_update": 0, "missing": 0, "drift": 0},
                ),
                "rule": rule_info,
                "skills_count": len(skill_items),
                "agents_count": len(agent_items),
                "skills": skill_items,
                "agents": agent_items,
            }
        )

    total_targets = sum(
        sc["sync"]["up_to_date"]
        + sc["sync"]["pending_update"]
        + sc["sync"]["missing"]
        + sc["sync"]["drift"]
        for sc in scopes_data
    )
    total_lib_skills = len(library_skills)
    mounted_lib_skills = sum(1 for name in library_skills if name in mounted_skill_sources)

    return {
        "version": __version__,
        "vault_dir": str(vault_dir),
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "tools": [{"id": t, "label": _TOOL_DISPLAY_NAMES.get(t, t)} for t in manifest.tools],
        "kpis": {
            "scopes": len(scopes_data),
            "targets": total_targets,
            "skills_total": total_lib_skills,
            "skills_mounted": mounted_lib_skills,
            "skills_standby": total_lib_skills - mounted_lib_skills,
            "skills_local_only": len(local_only_names),
            "agents_total": len(agents_rows),
            "warnings": len(report.warnings),
        },
        "warnings": list(report.warnings),
        "scope_names": scope_names,
        "scopes": scopes_data,
        "skills": skills_rows,
        "agents": agents_rows,
    }


def _safe_json_for_html(data: Any) -> str:
    raw = json.dumps(data, ensure_ascii=False)
    return (
        raw.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def render_dashboard_html(vault_dir: Path, manifest: Manifest) -> str:
    """Render a self-contained, read-only offline HTML Asset Dashboard."""
    data = _collect_dashboard_data(vault_dir, manifest)
    payload_json = _safe_json_for_html(data)
    escaped_version = html.escape(__version__, quote=True)

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>onerules 资产装配看板 v{escaped_version}</title>
<style>
  :root {{
    --bg: #f8fafc;
    --surface: #ffffff;
    --surface-muted: #f1f5f9;
    --border: #e2e8f0;
    --text: #0f172a;
    --text-muted: #475569;
    --text-subtle: #64748b;
    --accent: #2563eb;
    --accent-soft: #eff6ff;
    --ok: #15803d;
    --ok-bg: #dcfce7;
    --warn: #b45309;
    --warn-bg: #fef3c7;
    --danger: #b91c1c;
    --danger-bg: #fee2e2;
    --info: #1d4ed8;
    --info-bg: #dbeafe;
    --radius: 10px;
    --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace;
    --sans: ui-sans-serif, -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    font-family: var(--sans);
    background: var(--bg);
    color: var(--text);
    line-height: 1.5;
    -webkit-font-smoothing: antialiased;
  }}
  .container {{
    max-width: 1320px;
    margin: 0 auto;
    padding: 24px 20px 48px;
  }}
  header.topbar {{
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: flex-start;
    gap: 16px;
    margin-bottom: 20px;
  }}
  .brand {{
    display: flex;
    align-items: center;
    gap: 10px;
    flex-wrap: wrap;
  }}
  .brand h1 {{
    margin: 0;
    font-size: 22px;
    font-weight: 700;
    letter-spacing: -0.02em;
  }}
  .badge {{
    display: inline-flex;
    align-items: center;
    gap: 4px;
    padding: 2px 9px;
    border-radius: 999px;
    font-size: 12px;
    font-weight: 600;
    border: 1px solid var(--border);
    background: var(--surface);
    color: var(--text-muted);
  }}
  .badge-accent {{
    background: var(--accent-soft);
    border-color: #bfdbfe;
    color: var(--info);
  }}
  .meta-line {{
    margin-top: 6px;
    font-size: 13px;
    color: var(--text-muted);
    display: flex;
    flex-wrap: wrap;
    gap: 12px;
    align-items: center;
  }}
  code, .mono {{
    font-family: var(--mono);
    font-size: 0.9em;
  }}
  .tool-pills {{
    display: flex;
    gap: 6px;
    flex-wrap: wrap;
  }}
  .kpi-grid {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(175px, 1fr));
    gap: 12px;
    margin-bottom: 18px;
  }}
  .kpi-card {{
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 14px 16px;
  }}
  .kpi-label {{
    font-size: 12px;
    color: var(--text-subtle);
    font-weight: 600;
    text-transform: uppercase;
    letter-spacing: 0.03em;
  }}
  .kpi-value {{
    font-size: 24px;
    font-weight: 700;
    margin-top: 4px;
    line-height: 1.2;
  }}
  .kpi-sub {{
    font-size: 12px;
    color: var(--text-muted);
    margin-top: 4px;
  }}
  .banner {{
    border-radius: var(--radius);
    padding: 12px 16px;
    margin-bottom: 18px;
    border: 1px solid var(--border);
    font-size: 13px;
  }}
  .banner-ok {{
    background: var(--ok-bg);
    border-color: #bbf7d0;
    color: var(--ok);
    font-weight: 600;
  }}
  .banner-warn {{
    background: var(--warn-bg);
    border-color: #fde68a;
    color: #78350f;
  }}
  .banner-title {{
    font-weight: 700;
    margin-bottom: 6px;
  }}
  .banner ul {{
    margin: 0;
    padding-left: 18px;
  }}
  .banner li + li {{
    margin-top: 4px;
  }}
  .tabs {{
    display: flex;
    gap: 6px;
    border-bottom: 1px solid var(--border);
    margin-bottom: 18px;
    flex-wrap: wrap;
  }}
  .tab-btn {{
    appearance: none;
    background: transparent;
    border: none;
    border-bottom: 2px solid transparent;
    padding: 10px 14px;
    font-size: 14px;
    font-weight: 600;
    color: var(--text-muted);
    cursor: pointer;
    font-family: var(--sans);
  }}
  .tab-btn:hover {{
    color: var(--text);
  }}
  .tab-btn.active {{
    color: var(--accent);
    border-bottom-color: var(--accent);
  }}
  .panel {{
    display: none;
  }}
  .panel.active {{
    display: block;
  }}
  .card {{
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 16px;
    margin-bottom: 14px;
  }}
  .scope-head {{
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
    flex-wrap: wrap;
    gap: 10px;
    margin-bottom: 12px;
  }}
  .scope-title {{
    font-size: 16px;
    font-weight: 700;
  }}
  .scope-path {{
    font-size: 12px;
    color: var(--text-muted);
    font-family: var(--mono);
    word-break: break-all;
  }}
  .pills {{
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
  }}
  .pill {{
    display: inline-flex;
    align-items: center;
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 12px;
    font-weight: 600;
    white-space: nowrap;
  }}
  .pill-ok {{ background: var(--ok-bg); color: var(--ok); }}
  .pill-info {{ background: var(--info-bg); color: var(--info); }}
  .pill-warn {{ background: var(--warn-bg); color: var(--warn); }}
  .pill-danger {{ background: var(--danger-bg); color: var(--danger); }}
  .pill-muted {{ background: var(--surface-muted); color: var(--text-muted); }}
  .budget-grid {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
    gap: 12px;
    margin-bottom: 12px;
  }}
  .budget-box {{
    background: var(--bg);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 10px 12px;
  }}
  .budget-row {{
    display: flex;
    justify-content: space-between;
    font-size: 12px;
    color: var(--text-muted);
    margin-bottom: 6px;
    gap: 8px;
  }}
  .bar-track {{
    height: 8px;
    background: var(--border);
    border-radius: 999px;
    overflow: hidden;
  }}
  .bar-fill {{
    height: 100%;
    border-radius: 999px;
    transition: width 0.2s ease;
  }}
  .bar-ok {{ background: #16a34a; }}
  .bar-warn {{ background: #d97706; }}
  .bar-danger {{ background: #dc2626; }}
  .btn-toggle {{
    appearance: none;
    background: var(--surface-muted);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 5px 10px;
    font-size: 12px;
    font-weight: 600;
    color: var(--text);
    cursor: pointer;
    font-family: var(--sans);
  }}
  .btn-toggle:hover {{
    background: #e2e8f0;
  }}
  pre.rule-preview {{
    margin: 10px 0 0;
    padding: 12px;
    background: #0f172a;
    color: #e2e8f0;
    border-radius: 8px;
    font-family: var(--mono);
    font-size: 12px;
    line-height: 1.55;
    overflow: auto;
    max-height: 360px;
    white-space: pre-wrap;
    word-break: break-word;
  }}
  .toolbar {{
    display: flex;
    flex-wrap: wrap;
    gap: 10px;
    align-items: center;
    margin-bottom: 14px;
  }}
  .input {{
    padding: 7px 11px;
    border: 1px solid var(--border);
    border-radius: 8px;
    font-size: 13px;
    background: var(--surface);
    color: var(--text);
    font-family: var(--sans);
    min-width: 220px;
  }}
  select.input {{
    min-width: 160px;
  }}
  .chip-group {{
    display: flex;
    gap: 6px;
    flex-wrap: wrap;
  }}
  .chip {{
    appearance: none;
    border: 1px solid var(--border);
    background: var(--surface);
    color: var(--text-muted);
    border-radius: 999px;
    padding: 5px 12px;
    font-size: 12px;
    font-weight: 600;
    cursor: pointer;
    font-family: var(--sans);
  }}
  .chip.active {{
    background: var(--accent);
    border-color: var(--accent);
    color: #ffffff;
  }}
  .table-wrap {{
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    overflow-x: auto;
  }}
  table {{
    width: 100%;
    border-collapse: collapse;
    font-size: 13px;
  }}
  th, td {{
    padding: 10px 12px;
    border-bottom: 1px solid var(--border);
    text-align: left;
    vertical-align: top;
  }}
  th {{
    background: var(--surface-muted);
    font-weight: 700;
    font-size: 12px;
    color: var(--text-muted);
    white-space: nowrap;
  }}
  th.sticky-col, td.sticky-col {{
    position: sticky;
    left: 0;
    z-index: 2;
    background: var(--surface);
    min-width: 240px;
    max-width: 340px;
    border-right: 1px solid var(--border);
  }}
  th.sticky-col {{
    background: var(--surface-muted);
    z-index: 3;
  }}
  tr.skill-row {{
    cursor: pointer;
  }}
  tr.skill-row:hover td {{
    background: #f8fafc;
  }}
  tr.skill-detail td {{
    background: #f8fafc;
    font-size: 12px;
    color: var(--text-muted);
  }}
  .skill-name {{
    font-family: var(--mono);
    font-weight: 700;
    color: var(--text);
  }}
  .skill-desc {{
    font-size: 12px;
    color: var(--text-muted);
    margin-top: 2px;
  }}
  .cell-center {{
    text-align: center;
    white-space: nowrap;
  }}
  .empty-state {{
    background: var(--surface);
    border: 1px dashed var(--border);
    border-radius: var(--radius);
    padding: 32px 20px;
    text-align: center;
    color: var(--text-muted);
  }}
  .mount-list {{
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    margin-top: 8px;
  }}
  h3.section-sub {{
    margin: 18px 0 10px;
    font-size: 15px;
    font-weight: 700;
  }}
</style>
</head>
<body>
<div class="container">
  <header class="topbar">
    <div>
      <div class="brand">
        <h1>onerules 资产装配看板</h1>
        <span class="badge badge-accent" id="version-badge"></span>
        <span class="badge">只读视图 · Single Source of Truth</span>
      </div>
      <div class="meta-line">
        <span>真源路径：<code id="vault-path"></code></span>
        <span>生成时间：<span id="generated-at"></span></span>
      </div>
    </div>
    <div class="tool-pills" id="tool-pills"></div>
  </header>

  <section class="kpi-grid" id="kpi-grid"></section>
  <section id="warnings-banner"></section>

  <nav class="tabs" role="tablist">
    <button class="tab-btn active" data-tab="rules" type="button">总览与规则</button>
    <button class="tab-btn" data-tab="skills" type="button">Skills 装配矩阵</button>
    <button class="tab-btn" data-tab="agents" type="button">Agents 子代理</button>
    <button class="tab-btn" data-tab="mappings" type="button">三家映射参考</button>
  </nav>

  <section class="panel active" id="panel-rules"></section>
  <section class="panel" id="panel-skills"></section>
  <section class="panel" id="panel-agents"></section>
  <section class="panel" id="panel-mappings"></section>
</div>

<script id="onerules-data" type="application/json">{payload_json}</script>
<script>
(function () {{
  "use strict";
  var data = JSON.parse(document.getElementById("onerules-data").textContent);

  function el(tag, className, text) {{
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }}

  function clear(node) {{
    while (node.firstChild) node.removeChild(node.firstChild);
  }}

  // Header
  document.getElementById("version-badge").textContent = "v" + data.version;
  document.getElementById("vault-path").textContent = data.vault_dir;
  document.getElementById("generated-at").textContent = data.generated_at;
  var toolPills = document.getElementById("tool-pills");
  data.tools.forEach(function (t) {{
    toolPills.appendChild(el("span", "badge badge-accent", t.label));
  }});

  // KPIs
  var kpiGrid = document.getElementById("kpi-grid");
  var kpis = data.kpis;
  var kpiItems = [
    {{
      label: "纳管作用域",
      value: String(kpis.scopes),
      sub: "1 个 global + " + Math.max(0, kpis.scopes - 1) + " 个项目"
    }},
    {{
      label: "托管目标文件",
      value: String(kpis.targets),
      sub: "跨已启用工具的去重分发数"
    }},
    {{
      label: "统一库 Skills",
      value: kpis.skills_mounted + " / " + kpis.skills_total,
      sub: "已装配 " + kpis.skills_mounted + " · 备用 " + kpis.skills_standby + (kpis.skills_local_only ? " · 局部 " + kpis.skills_local_only : "")
    }},
    {{
      label: "Agents 子代理",
      value: String(kpis.agents_total),
      sub: "统一库与局部子代理总数"
    }},
    {{
      label: "诊断告警",
      value: String(kpis.warnings),
      sub: kpis.warnings === 0 ? "状态健康" : "请查看下方提示"
    }}
  ];
  kpiItems.forEach(function (item) {{
    var card = el("div", "kpi-card");
    card.appendChild(el("div", "kpi-label", item.label));
    card.appendChild(el("div", "kpi-value", item.value));
    card.appendChild(el("div", "kpi-sub", item.sub));
    kpiGrid.appendChild(card);
  }});

  // Warnings banner
  var bannerHost = document.getElementById("warnings-banner");
  if (!data.warnings.length) {{
    bannerHost.appendChild(el("div", "banner banner-ok", "全部诊断检查通过（0 告警）"));
  }} else {{
    var b = el("div", "banner banner-warn");
    b.appendChild(el("div", "banner-title", "诊断告警（" + data.warnings.length + " 项）"));
    var ul = el("ul");
    data.warnings.forEach(function (w) {{
      ul.appendChild(el("li", "", w));
    }});
    b.appendChild(ul);
    bannerHost.appendChild(b);
  }}

  // Tabs
  var tabButtons = document.querySelectorAll(".tab-btn");
  var panels = {{
    rules: document.getElementById("panel-rules"),
    skills: document.getElementById("panel-skills"),
    agents: document.getElementById("panel-agents"),
    mappings: document.getElementById("panel-mappings")
  }};
  tabButtons.forEach(function (btn) {{
    btn.addEventListener("click", function () {{
      var name = btn.getAttribute("data-tab");
      tabButtons.forEach(function (b) {{ b.classList.remove("active"); }});
      btn.classList.add("active");
      Object.keys(panels).forEach(function (k) {{
        panels[k].classList.toggle("active", k === name);
      }});
    }});
  }});

  // Panel 1: Rules & Scopes
  function buildBudgetBar(label, current, limit) {{
    var box = el("div", "budget-box");
    var row = el("div", "budget-row");
    row.appendChild(el("span", "", label));
    var pct = limit > 0 ? Math.min(100, Math.round((current / limit) * 100)) : 0;
    row.appendChild(el("strong", "mono", current.toLocaleString() + " / " + limit.toLocaleString() + " B (" + Math.round((current / limit) * 100) + "%)"));
    box.appendChild(row);
    var track = el("div", "bar-track");
    var fillClass = current > limit ? "bar-fill bar-danger" : (current >= limit * 0.8 ? "bar-fill bar-warn" : "bar-fill bar-ok");
    var fill = el("div", fillClass);
    fill.style.width = pct + "%";
    track.appendChild(fill);
    box.appendChild(track);
    return box;
  }}

  function renderRulesPanel() {{
    var host = panels.rules;
    clear(host);
    data.scopes.forEach(function (sc) {{
      var card = el("div", "card");
      var head = el("div", "scope-head");
      var left = el("div");
      left.appendChild(el("div", "scope-title", sc.label));
      left.appendChild(el("div", "scope-path", sc.path));
      head.appendChild(left);

      var pills = el("div", "pills");
      pills.appendChild(el("span", "pill pill-ok", "一致 " + sc.sync.up_to_date));
      if (sc.sync.pending_update > 0) pills.appendChild(el("span", "pill pill-info", "待更新 " + sc.sync.pending_update));
      if (sc.sync.missing > 0) pills.appendChild(el("span", "pill pill-warn", "缺失 " + sc.sync.missing));
      if (sc.sync.drift > 0) pills.appendChild(el("span", "pill pill-danger", "漂移 " + sc.sync.drift));
      pills.appendChild(el("span", "pill pill-muted", "Skills " + sc.skills_count));
      pills.appendChild(el("span", "pill pill-muted", "Agents " + sc.agents_count));
      head.appendChild(pills);
      card.appendChild(head);

      var budgets = el("div", "budget-grid");
      budgets.appendChild(buildBudgetBar("Antigravity 单文件上限", sc.rule.bytes, sc.rule.antigravity_limit));
      budgets.appendChild(buildBudgetBar("Codex 合并链预算 (" + sc.rule.codex_chain_label + ")", sc.rule.codex_chain_bytes, sc.rule.codex_limit));
      card.appendChild(budgets);

      if (sc.skills.length > 0) {{
        var skillWrap = el("div", "mount-list");
        skillWrap.appendChild(el("span", "pill pill-muted", "已装配 Skills:"));
        sc.skills.forEach(function (sk) {{
          var txt = sk.local ? (sk.target_name + " (local)") : (sk.aliased ? (sk.source + " -> " + sk.target_name) : sk.source);
          skillWrap.appendChild(el("span", sk.local ? "pill pill-info" : "pill pill-ok", txt));
        }});
        card.appendChild(skillWrap);
      }}

      var ruleLine = el("div", "meta-line");
      var ruleDesc = sc.rule.rel ? ("规则文件：" + sc.rule.rel + (sc.rule.exists ? (" (" + sc.rule.bytes + " B)") : (sc.rule.unsafe_symlink ? " (越界符号链接，已跳过读取)" : " (文件缺失)"))) : "未配置 rules 文件";
      ruleLine.appendChild(el("span", "", ruleDesc));

      if (sc.rule.exists) {{
        var btn = el("button", "btn-toggle", "展开规则全文");
        btn.type = "button";
        var pre = el("pre", "rule-preview", sc.rule.text);
        pre.style.display = "none";
        btn.addEventListener("click", function () {{
          var open = pre.style.display === "none";
          pre.style.display = open ? "block" : "none";
          btn.textContent = open ? "收起规则全文" : "展开规则全文";
        }});
        ruleLine.appendChild(btn);
        card.appendChild(ruleLine);
        card.appendChild(pre);
      }} else {{
        card.appendChild(ruleLine);
      }}

      host.appendChild(card);
    }});
  }}

  // Panel 2: Skills Matrix
  function renderSkillsPanel() {{
    var host = panels.skills;
    clear(host);

    var state = {{
      query: "",
      filter: "all",
      scope: "all",
      expanded: {{}}
    }};

    var toolbar = el("div", "toolbar");
    var searchInput = el("input", "input");
    searchInput.type = "search";
    searchInput.placeholder = "搜索 Skill 名称或简介...";
    toolbar.appendChild(searchInput);

    var chipGroup = el("div", "chip-group");
    var chipDefs = [
      ["all", "全部"],
      ["mounted", "已装配"],
      ["standby", "备用未装配"]
    ];
    var chipButtons = {{}};
    chipDefs.forEach(function (pair) {{
      var c = el("button", "chip" + (pair[0] === "all" ? " active" : ""), pair[1]);
      c.type = "button";
      c.addEventListener("click", function () {{
        state.filter = pair[0];
        Object.keys(chipButtons).forEach(function (k) {{
          chipButtons[k].classList.toggle("active", k === state.filter);
        }});
        drawTable();
      }});
      chipButtons[pair[0]] = c;
      chipGroup.appendChild(c);
    }});
    toolbar.appendChild(chipGroup);

    var scopeSelect = el("select", "input");
    scopeSelect.appendChild(el("option", "", "全部作用域")).value = "all";
    data.scope_names.forEach(function (sn) {{
      var opt = el("option", "", sn);
      opt.value = sn;
      scopeSelect.appendChild(opt);
    }});
    toolbar.appendChild(scopeSelect);

    var countBadge = el("span", "badge", "");
    toolbar.appendChild(countBadge);
    host.appendChild(toolbar);

    var tableWrap = el("div", "table-wrap");
    host.appendChild(tableWrap);

    searchInput.addEventListener("input", function () {{
      state.query = searchInput.value.trim().toLowerCase();
      drawTable();
    }});
    scopeSelect.addEventListener("change", function () {{
      state.scope = scopeSelect.value;
      drawTable();
    }});

    function drawTable() {{
      clear(tableWrap);
      var filtered = data.skills.filter(function (sk) {{
        if (state.filter === "mounted" && !sk.mounted) return false;
        if (state.filter === "standby" && sk.mounted) return false;
        if (state.scope !== "all") {{
          var cell = sk.cells[state.scope] || [];
          if (cell.length === 0) return false;
        }}
        if (state.query) {{
          var hay = (sk.name + " " + sk.summary + " " + sk.description).toLowerCase();
          if (hay.indexOf(state.query) === -1) return false;
        }}
        return true;
      }});

      countBadge.textContent = "显示 " + filtered.length + " / " + data.skills.length;

      if (!filtered.length) {{
        var empty = el("div", "empty-state", "没有匹配的 Skill。");
        tableWrap.appendChild(empty);
        return;
      }}

      var table = el("table");
      var thead = el("thead");
      var hrow = el("tr");
      hrow.appendChild(el("th", "sticky-col", "Skill / 简介"));
      data.scope_names.forEach(function (sn) {{
        var th = el("th", "cell-center", sn);
        hrow.appendChild(th);
      }});
      thead.appendChild(hrow);
      table.appendChild(thead);

      var tbody = el("tbody");
      filtered.forEach(function (sk) {{
        var tr = el("tr", "skill-row");
        var firstTd = el("td", "sticky-col");
        var nameLine = el("div");
        nameLine.appendChild(el("span", "skill-name", sk.name));
        if (sk.origin === "local") {{
          nameLine.appendChild(el("span", "pill pill-info", " local"));
        }}
        firstTd.appendChild(nameLine);
        if (sk.summary) {{
          firstTd.appendChild(el("div", "skill-desc", sk.summary));
        }}
        tr.appendChild(firstTd);

        data.scope_names.forEach(function (sn) {{
          var td = el("td", "cell-center");
          var items = sk.cells[sn] || [];
          if (!items.length) {{
            td.appendChild(el("span", "text-muted", "—"));
          }} else {{
            items.forEach(function (it, idx) {{
              if (idx > 0) td.appendChild(document.createTextNode(" "));
              if (it.type === "local") {{
                td.appendChild(el("span", "pill pill-info", "🔹 local"));
              }} else if (it.aliased) {{
                td.appendChild(el("span", "pill pill-ok", "✅ -> " + it.target_name));
              }} else {{
                td.appendChild(el("span", "pill pill-ok", "✅"));
              }}
            }});
          }}
          tr.appendChild(td);
        }});

        var detailTr = el("tr", "skill-detail");
        detailTr.style.display = state.expanded[sk.name] ? "table-row" : "none";
        var detailTd = el("td");
        detailTd.colSpan = 1 + data.scope_names.length;
        var detailMeta = el("div");
        detailMeta.appendChild(el("strong", "", "来源："));
        detailMeta.appendChild(document.createTextNode(sk.origin === "library" ? "统一库 (skills/)" : "目录局部 (skills_dir)"));
        detailMeta.appendChild(document.createTextNode(" ｜ "));
        detailMeta.appendChild(el("strong", "", "文件数："));
        detailMeta.appendChild(document.createTextNode(String(sk.file_count)));
        detailTd.appendChild(detailMeta);

        if (sk.description) {{
          var descP = el("div", "", sk.description);
          descP.style.marginTop = "6px";
          descP.style.whiteSpace = "pre-wrap";
          detailTd.appendChild(descP);
        }}

        var mountList = el("div", "mount-list");
        if (!sk.mounted_in.length) {{
          mountList.appendChild(el("span", "pill pill-muted", "未在任何作用域装配（备用）"));
        }} else {{
          sk.mounted_in.forEach(function (m) {{
            var label = m.scope + (m.target_name !== sk.name ? (" -> " + m.target_name) : "") + (m.origin === "local" ? " (local)" : "");
            mountList.appendChild(el("span", "pill pill-ok", label));
          }});
        }}
        detailTd.appendChild(mountList);
        detailTr.appendChild(detailTd);

        tr.addEventListener("click", function () {{
          var open = detailTr.style.display === "none";
          state.expanded[sk.name] = open;
          detailTr.style.display = open ? "table-row" : "none";
        }});

        tbody.appendChild(tr);
        tbody.appendChild(detailTr);
      }});
      table.appendChild(tbody);
      tableWrap.appendChild(table);
    }}

    drawTable();
  }}

  // Panel 3: Agents
  function renderAgentsPanel() {{
    var host = panels.agents;
    clear(host);
    if (!data.agents.length) {{
      var empty = el("div", "empty-state");
      empty.appendChild(el("div", "scope-title", "暂无纳管的 Agents 子代理"));
      var hint = el("p", "", "将 Markdown + YAML frontmatter 定义放入 ~/.onerules/agents/<name>.md，再通过 onerules mount <scope> <name> --kind agent 装配。");
      hint.style.marginBottom = "0";
      empty.appendChild(hint);
      host.appendChild(empty);
      return;
    }}

    data.agents.forEach(function (ag) {{
      var card = el("div", "card");
      var head = el("div", "scope-head");
      var left = el("div");
      left.appendChild(el("div", "scope-title mono", ag.id + (ag.display_name && ag.display_name !== ag.id ? (" (" + ag.display_name + ")") : "")));
      if (ag.description) {{
        left.appendChild(el("div", "skill-desc", ag.description));
      }}
      head.appendChild(left);

      var pills = el("div", "pills");
      pills.appendChild(el("span", ag.origin === "library" ? "pill pill-ok" : "pill pill-info", ag.origin === "library" ? "统一库" : "局部"));
      if (ag.codex_model) pills.appendChild(el("span", "pill pill-muted", "codex.model: " + ag.codex_model));
      if (ag.codex_reasoning) pills.appendChild(el("span", "pill pill-muted", "effort: " + ag.codex_reasoning));
      head.appendChild(pills);
      card.appendChild(head);

      var mlist = el("div", "mount-list");
      if (!ag.mounts.length) {{
        mlist.appendChild(el("span", "pill pill-muted", "未在任何作用域装配（备用）"));
      }} else {{
        ag.mounts.forEach(function (m) {{
          var txt = m.scope + (m.aliased ? (" -> " + m.target_name) : "") + (m.origin === "local" ? " (local)" : "");
          mlist.appendChild(el("span", "pill pill-ok", txt));
        }});
      }}
      card.appendChild(mlist);
      host.appendChild(card);
    }});
  }}

  // Panel 4: Static Tool Mappings Reference
  function renderMappingsPanel() {{
    var host = panels.mappings;
    clear(host);

    function makeTable(title, rows) {{
      var h = el("h3", "section-sub", title);
      host.appendChild(h);
      var wrap = el("div", "table-wrap");
      var table = el("table");
      var thead = el("thead");
      var hr = el("tr");
      ["类型", "真源来源", "Claude Code", "Codex CLI", "Antigravity"].forEach(function (c) {{
        hr.appendChild(el("th", "", c));
      }});
      thead.appendChild(hr);
      table.appendChild(thead);
      var tbody = el("tbody");
      rows.forEach(function (r) {{
        var tr = el("tr");
        r.forEach(function (cell, idx) {{
          var td = el("td");
          if (idx === 0) {{
            td.appendChild(el("strong", "", cell));
          }} else {{
            td.appendChild(el("code", "", cell));
          }}
          tr.appendChild(td);
        }});
        tbody.appendChild(tr);
      }});
      table.appendChild(tbody);
      wrap.appendChild(table);
      host.appendChild(wrap);
    }}

    makeTable("全局层映射（global）", [
      ["Rules", "global/AGENTS.md", "~/.claude/CLAUDE.md", "~/.codex/AGENTS.md", "~/.gemini/AGENTS.md"],
      ["Skills", "skills/<src>/ (或 global/skills/)", "~/.claude/skills/<target>/", "~/.codex/skills/<target>/", "~/.gemini/config/skills/<target>/"],
      ["Agents", "agents/<src>.md (或 global/agents/)", "~/.claude/agents/<target>.md", "~/.codex/agents/<target>.toml (编译)", "~/.gemini/config/agents/<target>.md"]
    ]);

    makeTable("项目层映射（projects.<id> -> <path>）", [
      ["Rules", "projects/<id>/AGENTS.md", "<path>/CLAUDE.md", "<path>/AGENTS.md", "<path>/AGENTS.md"],
      ["Skills", "skills/<src>/ (或 projects/<id>/skills/)", "<path>/.claude/skills/<target>/", "<path>/.agents/skills/<target>/", "<path>/.agents/skills/<target>/"],
      ["Agents", "agents/<src>.md (或 projects/<id>/agents/)", "<path>/.claude/agents/<target>.md", "<path>/.codex/agents/<target>.toml (编译)", "<path>/.agents/agents/<target>.md"]
    ]);

    var note = el("div", "card");
    note.style.marginTop = "14px";
    note.appendChild(el("div", "banner-title", "安全与同步不变量"));
    var ul = el("ul");
    [
      "严格单向复制/编译：sync 仅从真源写入目标目录，绝不反向修改 ~/.onerules/。",
      "别名映射仅在内存中重写 SKILL.md / Agent frontmatter 的 name 字段，真源库保持原样。",
      "Codex Agent 编译仅转发 frontmatter 中显式声明的 codex.model / codex.model_reasoning_effort，绝不泄漏 Claude 模型名。",
      "目标保持可写权限；若目标发生本地漂移或存在符号链接/符号链接父目录，默认报 CONFLICT 并跳过。"
    ].forEach(function (txt) {{
      ul.appendChild(el("li", "", txt));
    }});
    note.appendChild(ul);
    host.appendChild(note);
  }}

  renderRulesPanel();
  renderSkillsPanel();
  renderAgentsPanel();
  renderMappingsPanel();
}})();
</script>
</body>
</html>
"""


def write_dashboard_html(
    vault_dir: Path, manifest: Manifest, output_path: Path | None = None
) -> Path:
    """Atomically write the rendered DASHBOARD.html to output_path or vault/DASHBOARD.html."""
    target = output_path if output_path is not None else (vault_dir / DASHBOARD_FILENAME)
    if target.is_dir():
        raise ValueError(f"Dashboard output path is a directory: {target}")
    content = render_dashboard_html(vault_dir, manifest)
    return _atomic_write_text_file(target, content)
