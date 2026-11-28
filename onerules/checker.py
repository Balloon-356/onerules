"""Read-only status checks, size limit warnings, and inheritance/legacy diagnostics."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from onerules.manifest import Manifest, resolve_vault_subpath
from onerules.paths import home_dir
from onerules.state import load_state
from onerules.syncer import SyncError, build_sync_plan, classify_target

ANTIGRAVITY_RULE_MAX_BYTES = 24_000
CODEX_DOC_MAX_BYTES = 32_768


@dataclass
class ScopeStatus:
    scope: str
    up_to_date: int = 0
    pending_update: int = 0
    missing: int = 0
    drift: int = 0


@dataclass
class StatusReport:
    vault_dir: Path
    scopes: list[ScopeStatus] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def find_git_root(path: Path) -> Path | None:
    """Find the enclosing Git repository root (read-only .git check), or None."""
    cur = path.resolve()
    while True:
        if (cur / ".git").exists():
            return cur
        if cur == cur.parent:
            return None
        cur = cur.parent


def check_status(
    vault_dir: Path, manifest: Manifest, scope: str | None = None
) -> StatusReport:
    """Inspect vault and target state without mutating any files."""
    if scope is not None and scope != "global" and scope not in manifest.projects:
        raise SyncError(f"Unknown scope {scope!r}.")

    plan = build_sync_plan(vault_dir, manifest, scope=scope)
    state = load_state(vault_dir)

    scope_order: list[str] = []
    if scope is None or scope == "global":
        scope_order.append("global")
    for pid in sorted(manifest.projects):
        if scope is None or scope == pid:
            scope_order.append(pid)

    by_scope: dict[str, ScopeStatus] = {s: ScopeStatus(scope=s) for s in scope_order}

    for item in plan.items:
        bucket = by_scope[item.scope]
        status = classify_target(item, state)
        if status == "UP_TO_DATE":
            bucket.up_to_date += 1
        elif status == "UPDATE":
            bucket.pending_update += 1
        elif status == "CREATE":
            bucket.missing += 1
        else:
            bucket.drift += 1

    warnings: list[str] = list(plan.warnings)
    has_antigravity = "antigravity" in manifest.tools
    has_codex = "codex" in manifest.tools
    has_claude = "claude" in manifest.tools

    proj_paths: dict[str, Path] = {}
    proj_git_roots: dict[str, Path | None] = {}
    proj_rule_bytes: dict[str, int] = {}

    for pid in sorted(manifest.projects):
        proj = manifest.projects[pid]
        p_path = proj.resolved_path()
        proj_paths[pid] = p_path
        proj_git_roots[pid] = find_git_root(p_path) if p_path.exists() else None
        if proj.rules is not None:
            p_rules_path = resolve_vault_subpath(vault_dir, proj.rules, f"projects.{pid}.rules")
            proj_rule_bytes[pid] = p_rules_path.stat().st_size if p_rules_path.is_file() else 0
        else:
            proj_rule_bytes[pid] = 0

        if (scope is None or scope == pid) and not p_path.is_dir():
            warnings.append(
                f"Registered project '{pid}' directory does not exist: {p_path}"
            )

    # Rule size checks
    if manifest.global_config.rules is not None:
        global_rules_path = resolve_vault_subpath(
            vault_dir, manifest.global_config.rules, "global.rules"
        )
        global_rule_bytes = (
            global_rules_path.stat().st_size if global_rules_path.is_file() else 0
        )
    else:
        global_rule_bytes = 0

    if scope is None or scope == "global":
        if has_antigravity and global_rule_bytes > ANTIGRAVITY_RULE_MAX_BYTES:
            warnings.append(
                f"Size warning: global rules ({manifest.global_config.rules}) is "
                f"{global_rule_bytes} bytes (> {ANTIGRAVITY_RULE_MAX_BYTES} bytes Antigravity limit)."
            )
        if has_codex and global_rule_bytes > CODEX_DOC_MAX_BYTES:
            warnings.append(
                f"Size warning: global rules ({manifest.global_config.rules}) is "
                f"{global_rule_bytes} bytes (> {CODEX_DOC_MAX_BYTES} bytes Codex project_doc_max_bytes limit)."
            )

    for pid in sorted(manifest.projects):
        if scope is not None and scope != pid:
            continue
        proj = manifest.projects[pid]
        p_bytes = proj_rule_bytes[pid]
        if has_antigravity and p_bytes > ANTIGRAVITY_RULE_MAX_BYTES:
            warnings.append(
                f"Size warning: project '{pid}' rules ({proj.rules}) is "
                f"{p_bytes} bytes (> {ANTIGRAVITY_RULE_MAX_BYTES} bytes Antigravity limit)."
            )

        if has_codex:
            p_path = proj_paths[pid]
            p_git = proj_git_roots[pid]
            ancestors_in_same_git: list[str] = []
            if p_git is not None:
                for other_id in sorted(manifest.projects):
                    if other_id == pid:
                        continue
                    other_path = proj_paths[other_id]
                    if (
                        p_path != other_path
                        and p_path.is_relative_to(other_path)
                        and proj_git_roots[other_id] == p_git
                    ):
                        ancestors_in_same_git.append(other_id)

            chain_bytes = (
                global_rule_bytes
                + sum(proj_rule_bytes[anc] for anc in ancestors_in_same_git)
                + p_bytes
            )
            if chain_bytes > CODEX_DOC_MAX_BYTES:
                if ancestors_in_same_git:
                    chain_desc = " + ".join(["global", *ancestors_in_same_git, f"'{pid}'"])
                    warnings.append(
                        f"Size warning: {chain_desc} rules total {chain_bytes} bytes "
                        f"(> {CODEX_DOC_MAX_BYTES} bytes Codex project_doc_max_bytes limit)."
                    )
                else:
                    warnings.append(
                        f"Size warning: global + '{pid}' rules total {chain_bytes} bytes "
                        f"(> {CODEX_DOC_MAX_BYTES} bytes Codex project_doc_max_bytes limit)."
                    )

    # Legacy ~/CLAUDE.md check
    if has_claude:
        legacy_claude = home_dir() / "CLAUDE.md"
        if legacy_claude.exists() or legacy_claude.is_symlink():
            warnings.append(
                f"Legacy {legacy_claude} exists; Claude Code may double-load it alongside ~/.claude/CLAUDE.md."
            )

    # Nested non-git project path check (Claude inheritance divergence)
    if has_claude:
        proj_ids = sorted(manifest.projects)
        for i in range(len(proj_ids)):
            pid_a = proj_ids[i]
            path_a = proj_paths[pid_a]
            for j in range(i + 1, len(proj_ids)):
                pid_b = proj_ids[j]
                path_b = proj_paths[pid_b]
                if path_a == path_b:
                    continue
                if path_b.is_relative_to(path_a):
                    anc_id, anc_path, desc_id, desc_path = pid_a, path_a, pid_b, path_b
                elif path_a.is_relative_to(path_b):
                    anc_id, anc_path, desc_id, desc_path = pid_b, path_b, pid_a, path_a
                else:
                    continue

                if scope is not None and scope not in {anc_id, desc_id}:
                    continue

                git_anc = proj_git_roots[anc_id]
                git_desc = proj_git_roots[desc_id]
                if git_anc is None or git_anc != git_desc:
                    warnings.append(
                        f"Nested project warning: '{anc_id}' ({anc_path}) is an ancestor of "
                        f"'{desc_id}' ({desc_path}) outside a shared Git repository; "
                        "Claude Code inherits parent rules differently from Codex."
                    )

    return StatusReport(
        vault_dir=vault_dir,
        scopes=[by_scope[s] for s in scope_order],
        warnings=warnings,
    )
