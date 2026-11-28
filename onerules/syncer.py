"""One-way sync planner/applier, diff, prune, init, add, adopt, and detach."""

from __future__ import annotations

import difflib
import os
import shutil
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from onerules.agents_codec import compile_agent_file, rewrite_frontmatter_name
from onerules.catalog import write_skills_catalog
from onerules.manifest import (
    AssetMount,
    Manifest,
    ManifestError,
    ProjectConfig,
    default_manifest,
    load_manifest,
    resolve_vault_subpath,
    sanitize_project_id,
    save_manifest,
    validate_asset_name,
    validate_project_id,
    validate_project_target_path,
)
from onerules.paths import (
    IGNORED_SKILL_NAMES,
    compact_home_path,
    expand_user_path,
    global_agent_target,
    global_agents_root,
    global_rule_target,
    global_skill_target,
    global_skills_root,
    home_dir,
    is_ignored_skill_entry,
    project_agent_target,
    project_agents_root,
    project_rule_target,
    project_skill_target,
    project_skills_root,
    protected_parent_roots,
)
from onerules.state import StateEntry, load_state, save_state, sha256_bytes, sha256_file
from onerules.templates import DEFAULT_GLOBAL_RULES, GLOBAL_ONERULES_SNIPPET, project_rules_template


class SyncError(Exception):
    """Raised when a vault or sync operation cannot proceed safely."""


@dataclass
class PlannedFile:
    dst: Path
    managed_root: Path
    content: bytes
    executable: bool
    source: str
    kind: str
    scope: str
    tools: list[str]
    sha256: str


@dataclass
class SyncPlan:
    items: list[PlannedFile] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class SyncActionRecord:
    action: str  # CREATE, UPDATE, UP_TO_DATE, CONFLICT, PRUNE, PRUNE_CONFLICT
    dst: Path
    scope: str
    kind: str
    tools: list[str]
    source: str
    forced: bool = False
    detail: str = ""


@dataclass
class SyncResult:
    records: list[SyncActionRecord] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    dry_run: bool = False

    @property
    def has_conflicts(self) -> bool:
        return any(r.action in {"CONFLICT", "PRUNE_CONFLICT"} for r in self.records)

    def count(self, action: str) -> int:
        return sum(1 for r in self.records if r.action == action)


@dataclass
class DiffEntry:
    dst: Path
    source: str
    scope: str
    tools: list[str]
    status: str  # DIFF, MISSING, SYMLINK, SYMLINK_PARENT, DIR_CONFLICT
    diff_text: str


@dataclass
class InitResult:
    vault_dir: Path
    created: list[Path]
    skipped: list[Path]


@dataclass
class AddResult:
    project_id: str
    project_path: Path
    created_rules: bool


@dataclass
class AdoptGlobalResult:
    backup_dir: Path | None
    imported_rules: bool
    removed_legacy: bool
    imported_skills: list[str]
    imported_agents: list[str]
    warnings: list[str]


@dataclass
class AdoptProjectResult:
    project_id: str
    project_path: Path
    source_used: str
    backup_dir: Path
    imported_skills: list[str]
    imported_agents: list[str]
    warnings: list[str]


@dataclass
class DetachResult:
    project_id: str
    removed_files: list[Path]
    skipped_conflicts: list[Path]


@dataclass
class MountResult:
    scope: str
    kind: str
    source: str
    target_name: str


@dataclass
class UnmountResult:
    scope: str
    kind: str
    target_name: str
    source: str


def _dst_key(dst: Path) -> str:
    return os.path.abspath(str(dst))


def _is_binary(data: bytes) -> bool:
    if b"\x00" in data:
        return True
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return True
    return False


def _atomic_write_bytes(target: Path, data: bytes, executable: bool = False) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        if os.name != "nt":
            umask = os.umask(0o022)
            os.umask(umask)
            mode = (0o777 if executable else 0o666) & ~umask
            os.chmod(tmp_path, mode)
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _atomic_write_text(target: Path, text: str) -> None:
    _atomic_write_bytes(target, text.encode("utf-8"), executable=False)


def _has_symlinked_parent(root: Path | None, dst: Path) -> Path | None:
    """Return the first symlinked intermediate parent directory, or None."""
    parent_abs = Path(os.path.abspath(str(dst.parent)))
    if root is not None:
        root_abs = Path(os.path.abspath(str(root)))
        try:
            rel = parent_abs.relative_to(root_abs)
        except ValueError:
            rel = None
        if rel is not None:
            cur = root_abs
            for part in rel.parts:
                cur = cur / part
                if cur.is_symlink():
                    return cur
            return None

    # Fallback when managed root is unknown (e.g. deleted project in --prune):
    # check components up to structural tool directories.
    cur = parent_abs
    while cur != cur.parent:
        if cur.is_symlink():
            return cur
        if cur.name in {".claude", ".codex", ".gemini", ".agents"}:
            break
        cur = cur.parent
    return None


def _is_structural_protected_dir(cur: Path) -> bool:
    if cur.name in {".claude", ".codex", ".gemini", ".agents"}:
        return True
    if cur.name in {"skills", "agents", "config"} and cur.parent.name in {
        ".claude",
        ".codex",
        ".gemini",
        ".agents",
        "config",
    }:
        return True
    return False


def _cleanup_empty_parents(start_dir: Path, protected: set[Path]) -> None:
    protected_keys = {os.path.abspath(str(p)) for p in protected}
    protected_keys.update(os.path.abspath(str(p.resolve())) for p in protected)
    cur = start_dir
    while True:
        cur_abs = os.path.abspath(str(cur))
        if cur_abs in protected_keys or cur == cur.parent or _is_structural_protected_dir(cur):
            break
        if cur.is_symlink() or not cur.is_dir():
            break
        try:
            cur.rmdir()
        except OSError:
            break
        cur = cur.parent


def _ensure_inside_vault(vault_root: Path, path: Path, label: str) -> Path:
    if path.is_symlink() and not path.exists():
        raise SyncError(f"Broken symlink in vault ({label}): {path}")
    resolved = path.resolve()
    if resolved == vault_root or not resolved.is_relative_to(vault_root):
        raise SyncError(
            f"Symlink in vault escapes vault root ({label}): {path} -> {resolved}"
        )
    return resolved


def _add_planned_item(
    by_dst: dict[str, PlannedFile],
    dst: Path,
    managed_root: Path,
    content: bytes,
    executable: bool,
    source: str,
    kind: str,
    scope: str,
    tool: str,
) -> None:
    key = _dst_key(dst)
    digest = sha256_bytes(content)
    existing = by_dst.get(key)
    if existing is not None:
        if existing.sha256 == digest and existing.scope == scope and existing.kind == kind:
            if tool not in existing.tools:
                existing.tools.append(tool)
            return
        raise SyncError(
            f"Target collision at {key}: '{existing.source}' ({existing.scope}) "
            f"conflicts with '{source}' ({scope})."
        )
    by_dst[key] = PlannedFile(
        dst=Path(key),
        managed_root=managed_root,
        content=content,
        executable=executable,
        source=source,
        kind=kind,
        scope=scope,
        tools=[tool],
        sha256=digest,
    )


def _collect_scope_items(
    by_dst: dict[str, PlannedFile],
    warnings: list[str],
    vault_dir: Path,
    manifest: Manifest,
    tools: list[str],
    scope: str,
    rules_rel: str | None,
    skills_rel: str | None,
    agents_rel: str | None,
    skills_mounts: list[AssetMount],
    agents_mounts: list[AssetMount],
    project_path: Path | None,
) -> None:
    vault_root = vault_dir.resolve()
    managed_root = home_dir() if project_path is None else project_path

    if rules_rel is not None:
        rules_src = resolve_vault_subpath(vault_dir, rules_rel, f"{scope}.rules")
        if rules_src.is_symlink() or rules_src.exists():
            _ensure_inside_vault(vault_root, rules_src, f"{scope}.rules")
        if rules_src.is_file():
            rules_bytes = rules_src.read_bytes()
            rel_src = rules_src.relative_to(vault_root).as_posix()
            for tool in tools:
                dst = (
                    global_rule_target(tool)
                    if project_path is None
                    else project_rule_target(tool, project_path)
                )
                _add_planned_item(
                    by_dst,
                    dst=dst,
                    managed_root=managed_root,
                    content=rules_bytes,
                    executable=False,
                    source=rel_src,
                    kind="rules",
                    scope=scope,
                    tool=tool,
                )
        else:
            warnings.append(f"Missing rules file for scope '{scope}': {rules_rel}")

    def _plan_skill_dir(
        skill_dir: Path,
        target_name: str,
        rewrite_name: str | None,
        label_prefix: str,
    ) -> None:
        for dirpath, dirnames, filenames in os.walk(skill_dir, followlinks=False):
            valid_dirs: list[str] = []
            for d in sorted(dirnames):
                if d in IGNORED_SKILL_NAMES:
                    continue
                sub_dir = Path(dirpath) / d
                if sub_dir.is_symlink():
                    _ensure_inside_vault(
                        vault_root, sub_dir, f"{label_prefix}/{skill_dir.name}/{d}"
                    )
                valid_dirs.append(d)
            dirnames[:] = valid_dirs

            for fname in sorted(filenames):
                src_file = Path(dirpath) / fname
                rel_in_skill = src_file.relative_to(skill_dir)
                if is_ignored_skill_entry(rel_in_skill):
                    continue
                if src_file.is_symlink():
                    _ensure_inside_vault(
                        vault_root,
                        src_file,
                        f"{label_prefix}/{skill_dir.name}/{rel_in_skill.as_posix()}",
                    )
                if not src_file.is_file():
                    continue
                raw_bytes = src_file.read_bytes()
                if rewrite_name is not None and rel_in_skill == Path("SKILL.md"):
                    try:
                        text = raw_bytes.decode("utf-8")
                    except UnicodeDecodeError as exc:
                        raise SyncError(
                            f"Failed to decode {src_file} as UTF-8 for alias rewrite: {exc}"
                        ) from exc
                    content = rewrite_frontmatter_name(text, rewrite_name).encode("utf-8")
                else:
                    content = raw_bytes
                executable = bool(src_file.stat().st_mode & 0o111)
                rel_src = src_file.relative_to(vault_root).as_posix()
                for tool in tools:
                    skill_root = (
                        global_skill_target(tool, target_name)
                        if project_path is None
                        else project_skill_target(tool, project_path, target_name)
                    )
                    _add_planned_item(
                        by_dst,
                        dst=skill_root / rel_in_skill,
                        managed_root=managed_root,
                        content=content,
                        executable=executable,
                        source=rel_src,
                        kind="skills",
                        scope=scope,
                        tool=tool,
                    )

    mounted_skill_origins: dict[str, str] = {}
    if skills_mounts:
        skills_lib_root = resolve_vault_subpath(
            vault_dir, manifest.skills_library, "skills_library"
        )
        if skills_lib_root.is_symlink() or skills_lib_root.exists():
            _ensure_inside_vault(vault_root, skills_lib_root, "skills_library")
        for mount in skills_mounts:
            src_skill = skills_lib_root / mount.source
            if src_skill.is_symlink() or src_skill.exists():
                _ensure_inside_vault(
                    vault_root, src_skill, f"skills_library/{mount.source}"
                )
            if not src_skill.is_dir():
                raise SyncError(
                    f"Mounted skill '{mount.source}' (for scope '{scope}') not found in skills library: {src_skill}"
                )
            mounted_skill_origins[mount.target_name] = f"library:{mount.source}"
            _plan_skill_dir(
                src_skill,
                target_name=mount.target_name,
                rewrite_name=mount.target_name if mount.is_aliased else None,
                label_prefix=f"{scope}.library_skills",
            )

    if skills_rel is not None:
        skills_dir = resolve_vault_subpath(vault_dir, skills_rel, f"{scope}.skills_dir")
        if skills_dir.is_symlink() or skills_dir.exists():
            _ensure_inside_vault(vault_root, skills_dir, f"{scope}.skills_dir")
        if skills_dir.is_dir():
            for skill_entry in sorted(skills_dir.iterdir(), key=lambda p: p.name):
                if skill_entry.name in IGNORED_SKILL_NAMES:
                    continue
                if skill_entry.is_symlink() or skill_entry.is_dir():
                    _ensure_inside_vault(
                        vault_root, skill_entry, f"{scope}.skills/{skill_entry.name}"
                    )
                if not skill_entry.is_dir():
                    continue
                if skill_entry.name in mounted_skill_origins:
                    raise SyncError(
                        f"Skill collision in scope '{scope}': local skill '{skill_entry.name}' "
                        f"({skills_rel}/{skill_entry.name}) conflicts with mounted "
                        f"{mounted_skill_origins[skill_entry.name]}."
                    )
                _plan_skill_dir(
                    skill_entry,
                    target_name=skill_entry.name,
                    rewrite_name=None,
                    label_prefix=f"{scope}.skills",
                )

    def _plan_agent_file(
        agent_file: Path,
        target_name: str,
        rewrite_name: str | None,
    ) -> None:
        rel_src = agent_file.relative_to(vault_root).as_posix()
        raw_bytes = agent_file.read_bytes()
        rewritten_md_bytes: bytes | None = None
        compiled_codex: bytes | None = None
        for tool in tools:
            dst = (
                global_agent_target(tool, target_name)
                if project_path is None
                else project_agent_target(tool, project_path, target_name)
            )
            if tool == "codex":
                if compiled_codex is None:
                    compiled_codex = compile_agent_file(
                        agent_file, rel_src, name_override=rewrite_name
                    )
                content = compiled_codex
            elif rewrite_name is not None:
                if rewritten_md_bytes is None:
                    try:
                        text = raw_bytes.decode("utf-8")
                    except UnicodeDecodeError as exc:
                        raise SyncError(
                            f"Failed to decode {agent_file} as UTF-8 for alias rewrite: {exc}"
                        ) from exc
                    rewritten_md_bytes = rewrite_frontmatter_name(
                        text, rewrite_name
                    ).encode("utf-8")
                content = rewritten_md_bytes
            else:
                content = raw_bytes
            _add_planned_item(
                by_dst,
                dst=dst,
                managed_root=managed_root,
                content=content,
                executable=False,
                source=rel_src,
                kind="agents",
                scope=scope,
                tool=tool,
            )

    mounted_agent_origins: dict[str, str] = {}
    if agents_mounts:
        agents_lib_root = resolve_vault_subpath(
            vault_dir, manifest.agents_library, "agents_library"
        )
        if agents_lib_root.is_symlink() or agents_lib_root.exists():
            _ensure_inside_vault(vault_root, agents_lib_root, "agents_library")
        for mount in agents_mounts:
            src_agent = agents_lib_root / f"{mount.source}.md"
            if src_agent.is_symlink() or src_agent.exists():
                _ensure_inside_vault(
                    vault_root, src_agent, f"agents_library/{mount.source}.md"
                )
            if not src_agent.is_file():
                raise SyncError(
                    f"Mounted agent '{mount.source}' (for scope '{scope}') not found in agents library: {src_agent}"
                )
            mounted_agent_origins[mount.target_name] = f"library:{mount.source}"
            _plan_agent_file(
                src_agent,
                target_name=mount.target_name,
                rewrite_name=mount.target_name if mount.is_aliased else None,
            )

    if agents_rel is not None:
        agents_dir = resolve_vault_subpath(vault_dir, agents_rel, f"{scope}.agents_dir")
        if agents_dir.is_symlink() or agents_dir.exists():
            _ensure_inside_vault(vault_root, agents_dir, f"{scope}.agents_dir")
        if agents_dir.is_dir():
            for agent_file in sorted(agents_dir.glob("*.md"), key=lambda p: p.name):
                if agent_file.is_symlink() or agent_file.exists():
                    _ensure_inside_vault(
                        vault_root, agent_file, f"{scope}.agents/{agent_file.name}"
                    )
                if not agent_file.is_file():
                    continue
                if agent_file.stem in mounted_agent_origins:
                    raise SyncError(
                        f"Agent collision in scope '{scope}': local agent '{agent_file.stem}' "
                        f"({agents_rel}/{agent_file.name}) conflicts with mounted "
                        f"{mounted_agent_origins[agent_file.stem]}."
                    )
                _plan_agent_file(
                    agent_file,
                    target_name=agent_file.stem,
                    rewrite_name=None,
                )


def build_sync_plan(
    vault_dir: Path, manifest: Manifest, scope: str | None = None
) -> SyncPlan:
    """Build the deduplicated one-way sync plan for all or a single scope."""
    if scope is not None and scope != "global" and scope not in manifest.projects:
        raise SyncError(f"Unknown scope {scope!r}.")

    by_dst: dict[str, PlannedFile] = {}
    warnings: list[str] = []

    if scope is None or scope == "global":
        _collect_scope_items(
            by_dst,
            warnings,
            vault_dir=vault_dir,
            manifest=manifest,
            tools=manifest.tools,
            scope="global",
            rules_rel=manifest.global_config.rules,
            skills_rel=manifest.global_config.skills_dir,
            agents_rel=manifest.global_config.agents_dir,
            skills_mounts=manifest.global_config.skills,
            agents_mounts=manifest.global_config.agents,
            project_path=None,
        )

    for pid in sorted(manifest.projects):
        if scope is not None and scope != pid:
            continue
        proj = manifest.projects[pid]
        _collect_scope_items(
            by_dst,
            warnings,
            vault_dir=vault_dir,
            manifest=manifest,
            tools=manifest.tools,
            scope=pid,
            rules_rel=proj.rules,
            skills_rel=proj.skills_dir,
            agents_rel=proj.agents_dir,
            skills_mounts=proj.skills,
            agents_mounts=proj.agents,
            project_path=proj.resolved_path(),
        )

    return SyncPlan(items=list(by_dst.values()), warnings=warnings)


def classify_target(item: PlannedFile, state: dict[str, StateEntry]) -> str:
    """Classify target status: CREATE, UP_TO_DATE, UPDATE, or CONFLICT."""
    if _has_symlinked_parent(item.managed_root, item.dst) is not None:
        return "CONFLICT"

    dst = item.dst
    if dst.is_symlink():
        return "CONFLICT"
    if not dst.exists():
        return "CREATE"
    if dst.is_dir():
        return "CONFLICT"

    dst_sha = sha256_file(dst)
    prev = state.get(_dst_key(dst))

    if dst_sha == item.sha256:
        if os.name != "nt":
            dst_exec = bool(dst.stat().st_mode & 0o111)
            if dst_exec != item.executable:
                if prev is not None and prev.sha256 == dst_sha:
                    return "UPDATE"
                return "CONFLICT"
        return "UP_TO_DATE"

    if prev is not None and prev.sha256 == dst_sha:
        return "UPDATE"
    return "CONFLICT"


def _managed_root_for_scope(scope: str, manifest: Manifest) -> Path | None:
    if scope == "global":
        return home_dir()
    proj = manifest.projects.get(scope)
    return proj.resolved_path() if proj is not None else None


def apply_sync(
    vault_dir: Path,
    manifest: Manifest,
    scope: str | None = None,
    dry_run: bool = False,
    force: bool = False,
    prune: bool = False,
    no_catalog: bool = False,
) -> SyncResult:
    """Execute one-way sync from vault to tool targets."""
    plan = build_sync_plan(vault_dir, manifest, scope=scope)
    state = load_state(vault_dir)
    result = SyncResult(warnings=list(plan.warnings), dry_run=dry_run)
    state_changed = False

    try:
        for item in plan.items:
            action = classify_target(item, state)
            key = _dst_key(item.dst)
            new_entry = StateEntry(
                sha256=item.sha256,
                source=item.source,
                kind=item.kind,
                scope=item.scope,
                tools=list(item.tools),
            )

            if action in {"CREATE", "UPDATE"}:
                if not dry_run:
                    _atomic_write_bytes(item.dst, item.content, executable=item.executable)
                    state[key] = new_entry
                    state_changed = True
                result.records.append(
                    SyncActionRecord(
                        action=action,
                        dst=item.dst,
                        scope=item.scope,
                        kind=item.kind,
                        tools=list(item.tools),
                        source=item.source,
                    )
                )
            elif action == "UP_TO_DATE":
                if not dry_run and state.get(key) != new_entry:
                    state[key] = new_entry
                    state_changed = True
                result.records.append(
                    SyncActionRecord(
                        action="UP_TO_DATE",
                        dst=item.dst,
                        scope=item.scope,
                        kind=item.kind,
                        tools=list(item.tools),
                        source=item.source,
                    )
                )
            else:  # CONFLICT
                sym_parent = _has_symlinked_parent(item.managed_root, item.dst)
                if sym_parent is not None:
                    result.records.append(
                        SyncActionRecord(
                            action="CONFLICT",
                            dst=item.dst,
                            scope=item.scope,
                            kind=item.kind,
                            tools=list(item.tools),
                            source=item.source,
                            detail=f"symlinked parent directory: {sym_parent}",
                        )
                    )
                    continue

                if force:
                    if item.dst.is_dir() and not item.dst.is_symlink():
                        raise SyncError(
                            f"Cannot overwrite directory at {item.dst} with file '{item.source}'."
                        )
                    if not dry_run:
                        if item.dst.is_symlink():
                            item.dst.unlink()
                        _atomic_write_bytes(item.dst, item.content, executable=item.executable)
                        state[key] = new_entry
                        state_changed = True
                    result.records.append(
                        SyncActionRecord(
                            action="UPDATE",
                            dst=item.dst,
                            scope=item.scope,
                            kind=item.kind,
                            tools=list(item.tools),
                            source=item.source,
                            forced=True,
                        )
                    )
                else:
                    detail = (
                        "symlink at destination"
                        if item.dst.is_symlink()
                        else "local drift, permission diff, or unmanaged file"
                    )
                    result.records.append(
                        SyncActionRecord(
                            action="CONFLICT",
                            dst=item.dst,
                            scope=item.scope,
                            kind=item.kind,
                            tools=list(item.tools),
                            source=item.source,
                            detail=detail,
                        )
                    )

        if prune:
            planned_keys = {_dst_key(item.dst) for item in plan.items}
            protected = protected_parent_roots(
                proj.resolved_path() for proj in manifest.projects.values()
            )
            for target_key in sorted(list(state)):
                entry = state[target_key]
                if scope is not None and entry.scope != scope:
                    continue
                if target_key in planned_keys:
                    continue

                target = Path(target_key)
                managed_root = _managed_root_for_scope(entry.scope, manifest)
                sym_parent = _has_symlinked_parent(managed_root, target)
                if sym_parent is not None:
                    result.records.append(
                        SyncActionRecord(
                            action="PRUNE_CONFLICT",
                            dst=target,
                            scope=entry.scope,
                            kind=entry.kind,
                            tools=list(entry.tools),
                            source=entry.source,
                            detail=f"symlinked parent directory: {sym_parent}",
                        )
                    )
                    continue

                if target.is_symlink():
                    if force:
                        if not dry_run:
                            target.unlink()
                            if entry.kind in {"skills", "agents"}:
                                _cleanup_empty_parents(target.parent, protected)
                            del state[target_key]
                            state_changed = True
                        result.records.append(
                            SyncActionRecord(
                                action="PRUNE",
                                dst=target,
                                scope=entry.scope,
                                kind=entry.kind,
                                tools=list(entry.tools),
                                source=entry.source,
                                forced=True,
                            )
                        )
                    else:
                        result.records.append(
                            SyncActionRecord(
                                action="PRUNE_CONFLICT",
                                dst=target,
                                scope=entry.scope,
                                kind=entry.kind,
                                tools=list(entry.tools),
                                source=entry.source,
                                detail="symlink at destination",
                            )
                        )
                    continue

                if not target.exists():
                    if not dry_run:
                        del state[target_key]
                        state_changed = True
                    result.records.append(
                        SyncActionRecord(
                            action="PRUNE",
                            dst=target,
                            scope=entry.scope,
                            kind=entry.kind,
                            tools=list(entry.tools),
                            source=entry.source,
                            detail="already absent on disk",
                        )
                    )
                    continue

                if target.is_dir():
                    result.records.append(
                        SyncActionRecord(
                            action="PRUNE_CONFLICT",
                            dst=target,
                            scope=entry.scope,
                            kind=entry.kind,
                            tools=list(entry.tools),
                            source=entry.source,
                            detail="directory at tracked file path",
                        )
                    )
                    continue

                cur_sha = sha256_file(target)
                if cur_sha == entry.sha256 or force:
                    forced = cur_sha != entry.sha256
                    if not dry_run:
                        target.unlink()
                        if entry.kind in {"skills", "agents"}:
                            _cleanup_empty_parents(target.parent, protected)
                        del state[target_key]
                        state_changed = True
                    result.records.append(
                        SyncActionRecord(
                            action="PRUNE",
                            dst=target,
                            scope=entry.scope,
                            kind=entry.kind,
                            tools=list(entry.tools),
                            source=entry.source,
                            forced=forced,
                        )
                    )
                else:
                    result.records.append(
                        SyncActionRecord(
                            action="PRUNE_CONFLICT",
                            dst=target,
                            scope=entry.scope,
                            kind=entry.kind,
                            tools=list(entry.tools),
                            source=entry.source,
                            detail="locally modified since last sync",
                        )
                    )
    finally:
        if not dry_run and (state_changed or (state and not (vault_dir / ".state.json").exists())):
            save_state(vault_dir, state)

    if not dry_run and not no_catalog:
        write_skills_catalog(vault_dir, manifest)

    return result


def diff_targets(
    vault_dir: Path, manifest: Manifest, scope: str | None = None
) -> list[DiffEntry]:
    """Compute unified diffs for targets that differ from the vault's planned output."""
    plan = build_sync_plan(vault_dir, manifest, scope=scope)
    diffs: list[DiffEntry] = []

    for item in plan.items:
        sym_parent = _has_symlinked_parent(item.managed_root, item.dst)
        if sym_parent is not None:
            diffs.append(
                DiffEntry(
                    dst=item.dst,
                    source=item.source,
                    scope=item.scope,
                    tools=list(item.tools),
                    status="SYMLINK_PARENT",
                    diff_text=(
                        f"--- {item.dst} has symlinked parent directory {sym_parent}; "
                        f"refusing to read through symlink (vault:{item.source})\n"
                    ),
                )
            )
            continue

        if item.dst.is_symlink():
            target_desc = os.readlink(item.dst)
            if _is_binary(item.content):
                diff_text = (
                    f"Binary file {item.dst} (symlink -> {target_desc}) "
                    f"differs from vault:{item.source}\n"
                )
            else:
                src_lines = item.content.decode("utf-8").splitlines(keepends=True)
                diff_text = "".join(
                    difflib.unified_diff(
                        [],
                        src_lines,
                        fromfile=f"{item.dst} (symlink -> {target_desc})",
                        tofile=f"vault:{item.source}",
                    )
                )
            diffs.append(
                DiffEntry(
                    dst=item.dst,
                    source=item.source,
                    scope=item.scope,
                    tools=list(item.tools),
                    status="SYMLINK",
                    diff_text=diff_text,
                )
            )
        elif not item.dst.exists():
            if _is_binary(item.content):
                diff_text = (
                    f"Binary file {item.dst} (missing) differs from vault:{item.source}\n"
                )
            else:
                src_lines = item.content.decode("utf-8").splitlines(keepends=True)
                diff_text = "".join(
                    difflib.unified_diff(
                        [],
                        src_lines,
                        fromfile=f"{item.dst} (missing)",
                        tofile=f"vault:{item.source}",
                    )
                )
            diffs.append(
                DiffEntry(
                    dst=item.dst,
                    source=item.source,
                    scope=item.scope,
                    tools=list(item.tools),
                    status="MISSING",
                    diff_text=diff_text,
                )
            )
        elif item.dst.is_dir():
            diffs.append(
                DiffEntry(
                    dst=item.dst,
                    source=item.source,
                    scope=item.scope,
                    tools=list(item.tools),
                    status="DIR_CONFLICT",
                    diff_text=f"--- {item.dst} is a directory; expected regular file from vault:{item.source}\n",
                )
            )
        else:
            dst_bytes = item.dst.read_bytes()
            if sha256_bytes(dst_bytes) == item.sha256:
                continue
            if _is_binary(item.content) or _is_binary(dst_bytes):
                diff_text = f"Binary files {item.dst} and vault:{item.source} differ\n"
            else:
                src_lines = item.content.decode("utf-8").splitlines(keepends=True)
                dst_lines = dst_bytes.decode("utf-8").splitlines(keepends=True)
                diff_text = "".join(
                    difflib.unified_diff(
                        dst_lines,
                        src_lines,
                        fromfile=str(item.dst),
                        tofile=f"vault:{item.source}",
                    )
                )
            diffs.append(
                DiffEntry(
                    dst=item.dst,
                    source=item.source,
                    scope=item.scope,
                    tools=list(item.tools),
                    status="DIFF",
                    diff_text=diff_text,
                )
            )

    return diffs


def _ensure_vault_dirs(vault_dir: Path) -> list[Path]:
    created: list[Path] = []
    for rel in (
        Path("."),
        Path("skills"),
        Path("agents"),
        Path("global"),
        Path("global/skills"),
        Path("global/agents"),
        Path("projects"),
        Path("backups"),
    ):
        target = vault_dir if rel == Path(".") else vault_dir / rel
        if not target.exists():
            target.mkdir(parents=True, exist_ok=True)
            created.append(target)
    return created


def init_vault(vault_dir: Path) -> InitResult:
    """Initialize vault directory layout, manifest.json, and global/AGENTS.md if missing."""
    created = _ensure_vault_dirs(vault_dir)
    skipped: list[Path] = []

    manifest_path = vault_dir / "manifest.json"
    if not manifest_path.exists():
        save_manifest(vault_dir, default_manifest())
        created.append(manifest_path)
    else:
        skipped.append(manifest_path)

    global_rules = vault_dir / "global" / "AGENTS.md"
    if not global_rules.exists():
        _atomic_write_text(global_rules, DEFAULT_GLOBAL_RULES)
        created.append(global_rules)
    else:
        skipped.append(global_rules)

    return InitResult(vault_dir=vault_dir, created=created, skipped=skipped)


def add_project(vault_dir: Path, project_dir: Path, name: str | None = None) -> AddResult:
    """Register a project directory in manifest.json and create starter rules if absent."""
    manifest = load_manifest(vault_dir)
    resolved_dir = expand_user_path(project_dir)
    validate_project_target_path(resolved_dir, vault_dir)
    if not resolved_dir.exists() or not resolved_dir.is_dir():
        raise SyncError(f"Project directory does not exist: {resolved_dir}")

    project_id = validate_project_id(name) if name is not None else validate_project_id(
        sanitize_project_id(resolved_dir.name)
    )

    if project_id in manifest.projects:
        raise SyncError(f"Project ID '{project_id}' is already registered.")

    for existing_id, existing_proj in manifest.projects.items():
        if existing_proj.resolved_path() == resolved_dir:
            raise SyncError(
                f"Directory {resolved_dir} is already registered as '{existing_id}'."
            )

    proj_vault_dir = vault_dir / "projects" / project_id
    (proj_vault_dir / "skills").mkdir(parents=True, exist_ok=True)
    (proj_vault_dir / "agents").mkdir(parents=True, exist_ok=True)

    rules_rel = f"projects/{project_id}/AGENTS.md"
    rules_path = vault_dir / rules_rel
    created_rules = False
    if not rules_path.exists():
        _atomic_write_text(
            rules_path,
            project_rules_template(project_id, compact_home_path(resolved_dir)),
        )
        created_rules = True

    manifest.projects[project_id] = ProjectConfig(
        project_id=project_id,
        path=compact_home_path(resolved_dir),
        rules=rules_rel,
        skills_dir=f"projects/{project_id}/skills",
        agents_dir=f"projects/{project_id}/agents",
    )
    save_manifest(vault_dir, manifest)

    return AddResult(
        project_id=project_id,
        project_path=resolved_dir,
        created_rules=created_rules,
    )


def _create_backup_dir(vault_dir: Path, prefix: str) -> Path:
    backups_root = vault_dir / "backups"
    backups_root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    candidate = backups_root / f"{prefix}-{stamp}"
    counter = 1
    while candidate.exists():
        candidate = backups_root / f"{prefix}-{stamp}-{counter}"
        counter += 1
    candidate.mkdir(parents=True, exist_ok=False)
    return candidate


def _dir_snapshot_hashes(root: Path) -> dict[str, str]:
    snapshot: dict[str, str] = {}
    visited_dirs: set[tuple[int, int]] = set()

    def _walk(cur: Path) -> None:
        try:
            st = cur.stat()
        except OSError as exc:
            raise SyncError(f"Unreadable or broken symlink in skill directory {root}: {cur}") from exc
        dev_ino = (st.st_dev, st.st_ino)
        if dev_ino in visited_dirs:
            return
        visited_dirs.add(dev_ino)

        for entry in sorted(cur.iterdir(), key=lambda p: p.name):
            rel = entry.relative_to(root)
            if is_ignored_skill_entry(rel):
                continue
            if entry.is_symlink() and not entry.exists():
                raise SyncError(f"Broken symlink in skill directory {root}: {entry}")
            if entry.is_dir():
                _walk(entry)
            elif entry.is_file():
                snapshot[rel.as_posix()] = sha256_file(entry)

    _walk(root)
    return snapshot


def _validate_no_broken_symlinks(root: Path) -> None:
    visited_dirs: set[tuple[int, int]] = set()

    def _walk(cur: Path) -> None:
        try:
            st = cur.stat()
        except OSError as exc:
            raise SyncError(f"Broken symlink in skill directory {root}: {cur}") from exc
        dev_ino = (st.st_dev, st.st_ino)
        if dev_ino in visited_dirs:
            return
        visited_dirs.add(dev_ino)

        for entry in sorted(cur.iterdir(), key=lambda p: p.name):
            rel = entry.relative_to(root)
            if is_ignored_skill_entry(rel):
                continue
            if entry.is_symlink() and not entry.exists():
                raise SyncError(f"Broken symlink in skill directory {root}: {entry}")
            if entry.is_dir():
                _walk(entry)

    _walk(root)


def _import_skills_from_roots(
    source_roots: list[tuple[str, Path]],
    dest_skills_dir: Path,
    backup_dir: Path | None,
    force: bool,
    validate_asset: bool = False,
) -> tuple[list[str], list[str], list[str]]:
    imported: list[str] = []
    matched: list[str] = []
    warnings: list[str] = []
    dest_skills_dir.mkdir(parents=True, exist_ok=True)

    preexisting = {p.name for p in dest_skills_dir.iterdir() if p.is_dir()}
    seen_in_pass: set[str] = set()
    ignore_fn = shutil.ignore_patterns(".DS_Store", "__pycache__", "*.pyc")

    for label, root in source_roots:
        if not root.is_dir():
            continue
        for entry in sorted(root.iterdir(), key=lambda p: p.name):
            if entry.name.startswith(".") or entry.name in IGNORED_SKILL_NAMES:
                continue
            if entry.is_symlink() and not entry.exists():
                warnings.append(f"Skipping broken skill symlink: {entry}")
                continue
            if not entry.is_dir():
                continue

            if not (entry / "SKILL.md").is_file():
                warnings.append(
                    f"Skipping non-skill directory without SKILL.md: {entry}"
                )
                continue

            name = entry.name
            if validate_asset:
                try:
                    validate_asset_name(name, "skill")
                except ManifestError as exc:
                    warnings.append(f"Skipped skill '{name}' from {label} ({entry}): {exc}")
                    continue

            _validate_no_broken_symlinks(entry)

            dst_skill = dest_skills_dir / name

            if name in seen_in_pass:
                if _dir_snapshot_hashes(entry) == _dir_snapshot_hashes(dst_skill):
                    continue
                warnings.append(
                    f"Skipped skill '{name}' from {label} ({entry}): "
                    "already handled from an earlier tool in this run."
                )
                continue

            if name in preexisting:
                if _dir_snapshot_hashes(entry) == _dir_snapshot_hashes(dst_skill):
                    seen_in_pass.add(name)
                    matched.append(name)
                    continue
                if not force:
                    warnings.append(
                        f"Skipped skill '{name}' from {label} ({entry}): "
                        "differs from existing vault skill (use --force to overwrite)."
                    )
                    seen_in_pass.add(name)
                    continue
                if backup_dir is not None:
                    bkp_target = backup_dir / "existing_skills" / name
                    bkp_target.parent.mkdir(parents=True, exist_ok=True)
                    if not bkp_target.exists():
                        shutil.copytree(dst_skill, bkp_target, symlinks=False)
                shutil.rmtree(dst_skill)

            try:
                shutil.copytree(entry, dst_skill, symlinks=False, ignore=ignore_fn)
            except (shutil.Error, OSError) as exc:
                if dst_skill.exists():
                    shutil.rmtree(dst_skill, ignore_errors=True)
                raise SyncError(f"Failed copying skill '{name}' from {entry}: {exc}") from exc

            seen_in_pass.add(name)
            imported.append(name)
            matched.append(name)

    return imported, matched, warnings


def _import_agents_from_roots(
    source_roots: list[tuple[str, Path]],
    dest_agents_dir: Path,
    backup_dir: Path | None,
    force: bool,
    validate_asset: bool = False,
) -> tuple[list[str], list[str], list[str]]:
    imported: list[str] = []
    matched: list[str] = []
    warnings: list[str] = []
    dest_agents_dir.mkdir(parents=True, exist_ok=True)

    preexisting = {p.name for p in dest_agents_dir.glob("*.md") if p.is_file()}
    seen_in_pass: set[str] = set()

    for label, root in source_roots:
        if not root.is_dir():
            continue
        for entry in sorted(root.glob("*.md"), key=lambda p: p.name):
            if entry.is_symlink() and not entry.exists():
                warnings.append(f"Skipping broken agent symlink: {entry}")
                continue
            if not entry.is_file():
                continue
            fname = entry.name
            if validate_asset:
                try:
                    validate_asset_name(entry.stem, "agent")
                except ManifestError as exc:
                    warnings.append(f"Skipped agent '{fname}' from {label} ({entry}): {exc}")
                    continue
            data = entry.read_bytes()
            dst_agent = dest_agents_dir / fname

            if fname in seen_in_pass:
                if dst_agent.is_file() and dst_agent.read_bytes() == data:
                    continue
                warnings.append(
                    f"Skipped agent '{fname}' from {label} ({entry}): "
                    "already handled from an earlier tool in this run."
                )
                continue

            if fname in preexisting:
                if dst_agent.read_bytes() == data:
                    seen_in_pass.add(fname)
                    matched.append(entry.stem)
                    continue
                if not force:
                    warnings.append(
                        f"Skipped agent '{fname}' from {label} ({entry}): "
                        "differs from existing vault agent (use --force to overwrite)."
                    )
                    seen_in_pass.add(fname)
                    continue
                if backup_dir is not None:
                    bkp_target = backup_dir / "existing_agents" / fname
                    bkp_target.parent.mkdir(parents=True, exist_ok=True)
                    if not bkp_target.exists():
                        shutil.copy2(dst_agent, bkp_target)

            _atomic_write_bytes(dst_agent, data, executable=False)
            seen_in_pass.add(fname)
            imported.append(entry.stem)
            matched.append(entry.stem)

    return imported, matched, warnings


def _append_mounts(
    existing_mounts: list[AssetMount],
    names: list[str],
    scope: str,
    kind: str,
    warnings: list[str],
    local_dir: Path | None = None,
    local_rel: str | None = None,
) -> bool:
    changed = False
    existing_targets = {m.target_name for m in existing_mounts}
    for name in names:
        validate_asset_name(name, f"{scope}.{kind}")
        if name not in existing_targets:
            existing_mounts.append(AssetMount(source=name, target_name=name))
            existing_targets.add(name)
            changed = True
        if local_dir is not None and local_rel is not None:
            if kind == "skills" and (local_dir / name).is_dir():
                warnings.append(
                    f"Mounted skill '{name}' in scope '{scope}' also exists in local "
                    f"'{local_rel}/{name}'; sync will report a collision until the local duplicate is removed."
                )
            elif kind == "agents" and (local_dir / f"{name}.md").is_file():
                warnings.append(
                    f"Mounted agent '{name}' in scope '{scope}' also exists in local "
                    f"'{local_rel}/{name}.md'; sync will report a collision until the local duplicate is removed."
                )
    return changed


def adopt_global(
    vault_dir: Path,
    include_skills: bool = False,
    include_agents: bool = False,
    append_snippet: bool = False,
    remove_legacy: bool = False,
    force: bool = False,
    to_library: bool = False,
) -> AdoptGlobalResult:
    """Import ~/CLAUDE.md (and optionally skills/agents) into vault/global/ with backup."""
    _ensure_vault_dirs(vault_dir)
    manifest_path = vault_dir / "manifest.json"
    if not manifest_path.exists():
        manifest = default_manifest()
        save_manifest(vault_dir, manifest)
    else:
        manifest = load_manifest(vault_dir)

    home = home_dir()
    legacy_claude = home / "CLAUDE.md"
    vault_rules = vault_dir / "global" / "AGENTS.md"
    warnings: list[str] = []

    if (legacy_claude.exists() or legacy_claude.is_symlink()) and not legacy_claude.is_file():
        raise SyncError(f"Legacy path exists but is not a regular file: {legacy_claude}")

    has_legacy = legacy_claude.is_file()
    if has_legacy:
        if vault_rules.exists():
            try:
                existing_text = vault_rules.read_text(encoding="utf-8")
            except UnicodeDecodeError as exc:
                raise SyncError(f"Failed to decode {vault_rules} as UTF-8: {exc}") from exc
            if existing_text.strip() and not force:
                raise SyncError(
                    f"{vault_rules} already has content. Refusing to overwrite without --force."
                )
    elif not include_skills and not include_agents:
        raise SyncError(f"Legacy file not found: {legacy_claude}")
    else:
        warnings.append(f"Legacy file {legacy_claude} not found; skipped rules import.")

    backup_dir: Path | None = None
    if has_legacy or include_skills or include_agents:
        backup_dir = _create_backup_dir(vault_dir, "adopt-global")

    imported_rules = False
    removed_legacy = False
    if has_legacy:
        assert backup_dir is not None
        legacy_bytes = legacy_claude.read_bytes()
        try:
            text = legacy_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SyncError(f"Failed to decode {legacy_claude} as UTF-8: {exc}") from exc

        _atomic_write_bytes(backup_dir / "CLAUDE.md", legacy_bytes, executable=False)
        if vault_rules.exists():
            _atomic_write_bytes(
                backup_dir / "vault_global_AGENTS.md",
                vault_rules.read_bytes(),
                executable=False,
            )

        if append_snippet and GLOBAL_ONERULES_SNIPPET not in text:
            stripped = text.rstrip()
            text = (
                f"{stripped}\n\n{GLOBAL_ONERULES_SNIPPET}\n"
                if stripped
                else f"{GLOBAL_ONERULES_SNIPPET}\n"
            )
        _atomic_write_text(vault_rules, text)
        imported_rules = True
    elif append_snippet:
        if vault_rules.is_file():
            try:
                existing_text = vault_rules.read_text(encoding="utf-8")
            except UnicodeDecodeError as exc:
                raise SyncError(f"Failed to decode {vault_rules} as UTF-8: {exc}") from exc
            if GLOBAL_ONERULES_SNIPPET not in existing_text:
                if backup_dir is not None:
                    _atomic_write_bytes(
                        backup_dir / "vault_global_AGENTS.md",
                        existing_text.encode("utf-8"),
                        executable=False,
                    )
                stripped = existing_text.rstrip()
                updated = (
                    f"{stripped}\n\n{GLOBAL_ONERULES_SNIPPET}\n"
                    if stripped
                    else f"{GLOBAL_ONERULES_SNIPPET}\n"
                )
                _atomic_write_text(vault_rules, updated)
        elif not vault_rules.exists():
            _atomic_write_text(vault_rules, DEFAULT_GLOBAL_RULES)

    manifest_dirty = False
    imported_skills: list[str] = []
    if include_skills:
        skill_roots = [
            ("claude", global_skills_root("claude")),
            ("codex", global_skills_root("codex")),
            ("antigravity", global_skills_root("antigravity")),
        ]
        dest_skills = (
            resolve_vault_subpath(vault_dir, manifest.skills_library, "skills_library")
            if to_library
            else (vault_dir / "global" / "skills")
        )
        imported_skills, matched_skills, skill_warnings = _import_skills_from_roots(
            skill_roots,
            dest_skills,
            backup_dir=backup_dir,
            force=force,
            validate_asset=to_library,
        )
        warnings.extend(skill_warnings)
        if to_library:
            local_skills_dir = (
                resolve_vault_subpath(
                    vault_dir, manifest.global_config.skills_dir, "global.skills_dir"
                )
                if manifest.global_config.skills_dir is not None
                else None
            )
            if _append_mounts(
                manifest.global_config.skills,
                matched_skills,
                "global",
                "skills",
                warnings,
                local_dir=local_skills_dir,
                local_rel=manifest.global_config.skills_dir,
            ):
                manifest_dirty = True

    imported_agents: list[str] = []
    if include_agents:
        agent_roots = [
            ("claude", global_agents_root("claude")),
            ("antigravity", global_agents_root("antigravity")),
        ]
        dest_agents = (
            resolve_vault_subpath(vault_dir, manifest.agents_library, "agents_library")
            if to_library
            else (vault_dir / "global" / "agents")
        )
        imported_agents, matched_agents, agent_warnings = _import_agents_from_roots(
            agent_roots,
            dest_agents,
            backup_dir=backup_dir,
            force=force,
            validate_asset=to_library,
        )
        warnings.extend(agent_warnings)
        if to_library:
            local_agents_dir = (
                resolve_vault_subpath(
                    vault_dir, manifest.global_config.agents_dir, "global.agents_dir"
                )
                if manifest.global_config.agents_dir is not None
                else None
            )
            if _append_mounts(
                manifest.global_config.agents,
                matched_agents,
                "global",
                "agents",
                warnings,
                local_dir=local_agents_dir,
                local_rel=manifest.global_config.agents_dir,
            ):
                manifest_dirty = True

    if manifest_dirty:
        save_manifest(vault_dir, manifest)

    if remove_legacy and imported_rules:
        legacy_claude.unlink()
        removed_legacy = True

    return AdoptGlobalResult(
        backup_dir=backup_dir,
        imported_rules=imported_rules,
        removed_legacy=removed_legacy,
        imported_skills=imported_skills,
        imported_agents=imported_agents,
        warnings=warnings,
    )


def adopt_project(
    vault_dir: Path,
    project_dir: Path,
    name: str | None = None,
    from_source: str = "auto",
    include_skills: bool = False,
    include_agents: bool = False,
    force: bool = False,
    to_library: bool = False,
) -> AdoptProjectResult:
    """Import existing rules/skills/agents from a project dir into vault/projects/<id>/."""
    if from_source not in {"auto", "agents", "claude"}:
        raise SyncError(f"Invalid --from source {from_source!r}; expected auto, agents, or claude.")

    resolved_dir = expand_user_path(project_dir)
    validate_project_target_path(resolved_dir, vault_dir)
    if not resolved_dir.exists() or not resolved_dir.is_dir():
        raise SyncError(f"Project directory does not exist: {resolved_dir}")

    _ensure_vault_dirs(vault_dir)
    manifest_path = vault_dir / "manifest.json"
    if not manifest_path.exists():
        manifest = default_manifest()
        save_manifest(vault_dir, manifest)
    else:
        manifest = load_manifest(vault_dir)

    project_id = validate_project_id(name) if name is not None else validate_project_id(
        sanitize_project_id(resolved_dir.name)
    )

    if project_id in manifest.projects and not force:
        raise SyncError(
            f"Project ID '{project_id}' is already registered (use --force to re-adopt)."
        )
    for existing_id, existing_proj in manifest.projects.items():
        if existing_id != project_id and existing_proj.resolved_path() == resolved_dir:
            raise SyncError(
                f"Directory {resolved_dir} is already registered as '{existing_id}'."
            )

    agents_file = resolved_dir / "AGENTS.md"
    claude_file = resolved_dir / "CLAUDE.md"
    has_agents = agents_file.is_file()
    has_claude = claude_file.is_file()

    if from_source == "auto":
        if has_agents and has_claude:
            if agents_file.read_bytes() != claude_file.read_bytes():
                raise SyncError(
                    f"Both AGENTS.md and CLAUDE.md exist in {resolved_dir} with different content. "
                    "Re-run with '--from agents' or '--from claude', or merge them manually."
                )
            chosen_file = agents_file
            source_used = "AGENTS.md (identical to CLAUDE.md)"
        elif has_agents:
            chosen_file = agents_file
            source_used = "AGENTS.md"
        elif has_claude:
            chosen_file = claude_file
            source_used = "CLAUDE.md"
        else:
            raise SyncError(f"Neither AGENTS.md nor CLAUDE.md found in {resolved_dir}.")
    elif from_source == "agents":
        if not has_agents:
            raise SyncError(f"AGENTS.md not found in {resolved_dir}.")
        chosen_file = agents_file
        source_used = "AGENTS.md"
    else:
        if not has_claude:
            raise SyncError(f"CLAUDE.md not found in {resolved_dir}.")
        chosen_file = claude_file
        source_used = "CLAUDE.md"

    chosen_bytes = chosen_file.read_bytes()
    rules_rel = f"projects/{project_id}/AGENTS.md"
    vault_rules = vault_dir / rules_rel
    if vault_rules.exists() and not force:
        if not vault_rules.is_file() or vault_rules.read_bytes() != chosen_bytes:
            raise SyncError(
                f"{vault_rules} already exists with different content (use --force to overwrite)."
            )

    backup_dir = _create_backup_dir(vault_dir, f"adopt-{project_id}")
    if has_agents:
        _atomic_write_bytes(backup_dir / "AGENTS.md", agents_file.read_bytes())
    if has_claude:
        _atomic_write_bytes(backup_dir / "CLAUDE.md", claude_file.read_bytes())

    proj_vault_dir = vault_dir / "projects" / project_id
    (proj_vault_dir / "skills").mkdir(parents=True, exist_ok=True)
    (proj_vault_dir / "agents").mkdir(parents=True, exist_ok=True)

    if vault_rules.exists():
        _atomic_write_bytes(backup_dir / "vault_project_AGENTS.md", vault_rules.read_bytes())
    _atomic_write_bytes(vault_rules, chosen_bytes)

    existing_proj = manifest.projects.get(project_id)
    proj_skills_mounts = list(existing_proj.skills) if existing_proj is not None else []
    proj_agents_mounts = list(existing_proj.agents) if existing_proj is not None else []

    warnings: list[str] = []
    imported_skills: list[str] = []
    if include_skills:
        skill_roots = [
            ("claude", project_skills_root("claude", resolved_dir)),
            ("agents", project_skills_root("codex", resolved_dir)),
        ]
        dest_skills = (
            resolve_vault_subpath(vault_dir, manifest.skills_library, "skills_library")
            if to_library
            else (proj_vault_dir / "skills")
        )
        imported_skills, matched_skills, skill_warnings = _import_skills_from_roots(
            skill_roots,
            dest_skills,
            backup_dir=backup_dir,
            force=force,
            validate_asset=to_library,
        )
        warnings.extend(skill_warnings)
        if to_library:
            _append_mounts(
                proj_skills_mounts,
                matched_skills,
                project_id,
                "skills",
                warnings,
                local_dir=proj_vault_dir / "skills",
                local_rel=f"projects/{project_id}/skills",
            )

    imported_agents: list[str] = []
    if include_agents:
        agent_roots = [
            ("claude", project_agents_root("claude", resolved_dir)),
            ("antigravity", project_agents_root("antigravity", resolved_dir)),
        ]
        dest_agents = (
            resolve_vault_subpath(vault_dir, manifest.agents_library, "agents_library")
            if to_library
            else (proj_vault_dir / "agents")
        )
        imported_agents, matched_agents, agent_warnings = _import_agents_from_roots(
            agent_roots,
            dest_agents,
            backup_dir=backup_dir,
            force=force,
            validate_asset=to_library,
        )
        warnings.extend(agent_warnings)
        if to_library:
            _append_mounts(
                proj_agents_mounts,
                matched_agents,
                project_id,
                "agents",
                warnings,
                local_dir=proj_vault_dir / "agents",
                local_rel=f"projects/{project_id}/agents",
            )

    manifest.projects[project_id] = ProjectConfig(
        project_id=project_id,
        path=compact_home_path(resolved_dir),
        rules=rules_rel,
        skills_dir=f"projects/{project_id}/skills",
        agents_dir=f"projects/{project_id}/agents",
        skills=proj_skills_mounts,
        agents=proj_agents_mounts,
    )
    save_manifest(vault_dir, manifest)

    return AdoptProjectResult(
        project_id=project_id,
        project_path=resolved_dir,
        source_used=source_used,
        backup_dir=backup_dir,
        imported_skills=imported_skills,
        imported_agents=imported_agents,
        warnings=warnings,
    )


def detach_project(
    vault_dir: Path,
    project_id: str,
    clean: bool = False,
    force: bool = False,
) -> DetachResult:
    """Remove a project from manifest.json, leaving vault files intact as backup."""
    manifest = load_manifest(vault_dir)
    if project_id not in manifest.projects:
        raise ManifestError(f"Project '{project_id}' is not registered in manifest.json.")

    proj = manifest.projects[project_id]
    proj_root = proj.resolved_path()
    removed_files: list[Path] = []
    skipped_conflicts: list[Path] = []

    if clean:
        state = load_state(vault_dir)
        protected = protected_parent_roots(
            p.resolved_path() for p in manifest.projects.values()
        )
        state_changed = False
        try:
            for target_key in sorted(list(state)):
                entry = state[target_key]
                if entry.scope != project_id:
                    continue
                target = Path(target_key)
                if _has_symlinked_parent(proj_root, target) is not None:
                    skipped_conflicts.append(target)
                    continue

                if target.is_symlink():
                    if force:
                        target.unlink()
                        if entry.kind in {"skills", "agents"}:
                            _cleanup_empty_parents(target.parent, protected)
                        del state[target_key]
                        state_changed = True
                        removed_files.append(target)
                    else:
                        skipped_conflicts.append(target)
                    continue

                if not target.exists():
                    del state[target_key]
                    state_changed = True
                    continue

                if target.is_dir():
                    skipped_conflicts.append(target)
                    continue

                cur_sha = sha256_file(target)
                if cur_sha == entry.sha256 or force:
                    target.unlink()
                    if entry.kind in {"skills", "agents"}:
                        _cleanup_empty_parents(target.parent, protected)
                    del state[target_key]
                    state_changed = True
                    removed_files.append(target)
                else:
                    skipped_conflicts.append(target)
        finally:
            if state_changed:
                save_state(vault_dir, state)

    manifest.projects.pop(project_id)
    save_manifest(vault_dir, manifest)

    return DetachResult(
        project_id=project_id,
        removed_files=removed_files,
        skipped_conflicts=skipped_conflicts,
    )


def mount_asset(
    vault_dir: Path,
    scope: str,
    source_name: str,
    kind: str = "skill",
    alias: str | None = None,
) -> MountResult:
    """Mount a skill or agent from the unified vault library onto a scope."""
    if kind not in {"skill", "agent"}:
        raise SyncError(f"Invalid asset kind {kind!r}; expected 'skill' or 'agent'.")

    manifest = load_manifest(vault_dir)
    if scope != "global" and scope not in manifest.projects:
        raise SyncError(f"Unknown scope {scope!r}.")

    validated_source = validate_asset_name(source_name, "source")
    target_name = (
        validate_asset_name(alias, "alias") if alias is not None else validated_source
    )
    vault_root = vault_dir.resolve()

    if kind == "skill":
        lib_root = resolve_vault_subpath(vault_dir, manifest.skills_library, "skills_library")
        src_path = lib_root / validated_source
        if src_path.is_symlink() or src_path.exists():
            _ensure_inside_vault(vault_root, src_path, f"skills_library/{validated_source}")
        if not src_path.is_dir():
            raise SyncError(
                f"Skill '{validated_source}' not found in skills library: {src_path}"
            )
        mounts = (
            manifest.global_config.skills
            if scope == "global"
            else manifest.projects[scope].skills
        )
        local_rel = (
            manifest.global_config.skills_dir
            if scope == "global"
            else manifest.projects[scope].skills_dir
        )
        if local_rel is not None:
            local_path = resolve_vault_subpath(vault_dir, local_rel, f"{scope}.skills_dir") / target_name
            if local_path.is_dir():
                raise SyncError(
                    f"Cannot mount '{target_name}' in scope '{scope}': collides with local skill {local_rel}/{target_name}."
                )
    else:
        lib_root = resolve_vault_subpath(vault_dir, manifest.agents_library, "agents_library")
        src_path = lib_root / f"{validated_source}.md"
        if src_path.is_symlink() or src_path.exists():
            _ensure_inside_vault(vault_root, src_path, f"agents_library/{validated_source}.md")
        if not src_path.is_file():
            raise SyncError(
                f"Agent '{validated_source}' not found in agents library: {src_path}"
            )
        mounts = (
            manifest.global_config.agents
            if scope == "global"
            else manifest.projects[scope].agents
        )
        local_rel = (
            manifest.global_config.agents_dir
            if scope == "global"
            else manifest.projects[scope].agents_dir
        )
        if local_rel is not None:
            local_path = (
                resolve_vault_subpath(vault_dir, local_rel, f"{scope}.agents_dir")
                / f"{target_name}.md"
            )
            if local_path.is_file():
                raise SyncError(
                    f"Cannot mount '{target_name}' in scope '{scope}': collides with local agent {local_rel}/{target_name}.md."
                )

    if any(m.target_name == target_name for m in mounts):
        raise SyncError(
            f"Target name '{target_name}' ({kind}) is already mounted in scope '{scope}'."
        )

    mounts.append(AssetMount(source=validated_source, target_name=target_name))
    save_manifest(vault_dir, manifest)

    return MountResult(
        scope=scope,
        kind=kind,
        source=validated_source,
        target_name=target_name,
    )


def unmount_asset(
    vault_dir: Path,
    scope: str,
    target_name: str,
    kind: str = "skill",
) -> UnmountResult:
    """Unmount a library skill or agent from a scope in manifest.json."""
    if kind not in {"skill", "agent"}:
        raise SyncError(f"Invalid asset kind {kind!r}; expected 'skill' or 'agent'.")

    manifest = load_manifest(vault_dir)
    if scope != "global" and scope not in manifest.projects:
        raise SyncError(f"Unknown scope {scope!r}.")

    mounts = (
        manifest.global_config.skills
        if (scope == "global" and kind == "skill")
        else manifest.global_config.agents
        if (scope == "global" and kind == "agent")
        else manifest.projects[scope].skills
        if kind == "skill"
        else manifest.projects[scope].agents
    )

    idx_to_remove: int | None = None
    removed_source = ""
    for idx, mount in enumerate(mounts):
        if mount.target_name == target_name:
            idx_to_remove = idx
            removed_source = mount.source
            break

    if idx_to_remove is None:
        raise SyncError(
            f"{kind.capitalize()} '{target_name}' is not mounted in scope '{scope}'."
        )

    mounts.pop(idx_to_remove)
    save_manifest(vault_dir, manifest)

    return UnmountResult(
        scope=scope,
        kind=kind,
        target_name=target_name,
        source=removed_source,
    )
