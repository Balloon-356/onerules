"""Command-line interface for onerules."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Sequence

from onerules import __version__
from onerules.agents_codec import AgentCodecError
from onerules.checker import check_status
from onerules.manifest import ManifestError, load_manifest
from onerules.paths import resolve_vault_dir
from onerules.state import StateError
from onerules.syncer import (
    SyncError,
    add_project,
    adopt_global,
    adopt_project,
    apply_sync,
    detach_project,
    diff_targets,
    init_vault,
)


def _add_vault_arg(parser: argparse.ArgumentParser, suppress_default: bool = False) -> None:
    kwargs: dict[str, object] = {
        "metavar": "PATH",
        "help": "Override vault directory (default: $ONERULES_HOME or ~/.onerules).",
    }
    if suppress_default:
        kwargs["default"] = argparse.SUPPRESS
    parser.add_argument("--vault", **kwargs)  # type: ignore[arg-type]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="onerules",
        description="One-way single-source-of-truth config distributor for Claude Code, Codex, and Antigravity.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    _add_vault_arg(parser, suppress_default=False)

    subparsers = parser.add_subparsers(dest="command", required=True)

    p_init = subparsers.add_parser("init", help="Initialize ~/.onerules vault structure.")
    _add_vault_arg(p_init, suppress_default=True)

    p_add = subparsers.add_parser("add", help="Register a project directory in manifest.json.")
    _add_vault_arg(p_add, suppress_default=True)
    p_add.add_argument("dir", help="Target project directory path.")
    p_add.add_argument("--name", dest="name", default=None, help="Custom project ID.")

    p_adopt_global = subparsers.add_parser(
        "adopt-global",
        help="Import ~/CLAUDE.md (and optionally skills/agents) into vault/global/.",
    )
    _add_vault_arg(p_adopt_global, suppress_default=True)
    p_adopt_global.add_argument("--include-skills", action="store_true", help="Also import existing tool skills.")
    p_adopt_global.add_argument("--include-agents", action="store_true", help="Also import existing tool agents.")
    p_adopt_global.add_argument(
        "--append-snippet",
        action="store_true",
        help="Append the onerules overview snippet to global/AGENTS.md.",
    )
    p_adopt_global.add_argument(
        "--remove-legacy",
        action="store_true",
        help="Remove ~/CLAUDE.md after backing it up and importing.",
    )
    p_adopt_global.add_argument("--force", action="store_true", help="Overwrite existing vault global files.")

    p_adopt = subparsers.add_parser(
        "adopt",
        help="Import existing rules (and optionally skills/agents) from a project directory.",
    )
    _add_vault_arg(p_adopt, suppress_default=True)
    p_adopt.add_argument("dir", help="Project directory to adopt from.")
    p_adopt.add_argument("--name", dest="name", default=None, help="Custom project ID.")
    p_adopt.add_argument(
        "--from",
        dest="from_source",
        choices=("auto", "agents", "claude"),
        default="auto",
        help="Rule source when adopting (default: auto).",
    )
    p_adopt.add_argument("--include-skills", action="store_true", help="Also import local project skills.")
    p_adopt.add_argument("--include-agents", action="store_true", help="Also import local project agents.")
    p_adopt.add_argument("--force", action="store_true", help="Overwrite existing vault project files.")

    p_sync = subparsers.add_parser("sync", help="Perform one-way sync from vault to target directories.")
    _add_vault_arg(p_sync, suppress_default=True)
    p_sync.add_argument("--dry-run", action="store_true", help="Preview actions without writing files.")
    p_sync.add_argument("--force", action="store_true", help="Overwrite conflicting targets.")
    p_sync.add_argument("--prune", action="store_true", help="Remove previously managed targets no longer in vault.")
    p_sync.add_argument("--scope", default=None, help="Restrict sync to 'global' or a specific project ID.")

    p_diff = subparsers.add_parser("diff", help="Show unified diffs for targets that differ from the vault.")
    _add_vault_arg(p_diff, suppress_default=True)
    p_diff.add_argument("--scope", default=None, help="Restrict diff to 'global' or a specific project ID.")

    p_status = subparsers.add_parser("status", help="Show read-only sync status and diagnostic warnings.")
    _add_vault_arg(p_status, suppress_default=True)
    p_status.add_argument("--scope", default=None, help="Restrict status to 'global' or a specific project ID.")

    p_detach = subparsers.add_parser("detach", help="Unregister a project from manifest.json.")
    _add_vault_arg(p_detach, suppress_default=True)
    p_detach.add_argument("project_id", help="Registered project ID to detach.")
    p_detach.add_argument("--clean", action="store_true", help="Remove unmodified managed copies tracked in .state.json.")
    p_detach.add_argument("--force", action="store_true", help="With --clean, also remove locally modified copies.")

    return parser


def _cmd_init(vault_dir: Path) -> int:
    res = init_vault(vault_dir)
    print(f"Initialized vault at {res.vault_dir}")
    for path in res.created:
        print(f"  CREATE {path}")
    for path in res.skipped:
        print(f"  EXISTS {path}")
    return 0


def _cmd_add(vault_dir: Path, args: argparse.Namespace) -> int:
    res = add_project(vault_dir, Path(args.dir), name=args.name)
    print(f"Registered project '{res.project_id}' -> {res.project_path}")
    if res.created_rules:
        print(f"  CREATE {vault_dir / 'projects' / res.project_id / 'AGENTS.md'}")
    return 0


def _cmd_adopt_global(vault_dir: Path, args: argparse.Namespace) -> int:
    res = adopt_global(
        vault_dir,
        include_skills=args.include_skills,
        include_agents=args.include_agents,
        append_snippet=args.append_snippet,
        remove_legacy=args.remove_legacy,
        force=args.force,
    )
    if res.backup_dir is not None:
        print(f"Backup saved to {res.backup_dir}")
    if res.imported_rules:
        print(f"Imported global rules -> {vault_dir / 'global' / 'AGENTS.md'}")
    if res.removed_legacy:
        print("Removed legacy ~/CLAUDE.md")
    if res.imported_skills:
        print(f"Imported skills ({len(res.imported_skills)}): {', '.join(res.imported_skills)}")
    if res.imported_agents:
        print(f"Imported agents ({len(res.imported_agents)}): {', '.join(res.imported_agents)}")
    for warn in res.warnings:
        print(f"WARNING: {warn}", file=sys.stderr)
    return 0


def _cmd_adopt(vault_dir: Path, args: argparse.Namespace) -> int:
    res = adopt_project(
        vault_dir,
        Path(args.dir),
        name=args.name,
        from_source=args.from_source,
        include_skills=args.include_skills,
        include_agents=args.include_agents,
        force=args.force,
    )
    print(f"Adopted '{res.project_id}' ({res.project_path}) from {res.source_used}")
    print(f"Backup saved to {res.backup_dir}")
    if res.imported_skills:
        print(f"Imported skills ({len(res.imported_skills)}): {', '.join(res.imported_skills)}")
    if res.imported_agents:
        print(f"Imported agents ({len(res.imported_agents)}): {', '.join(res.imported_agents)}")
    for warn in res.warnings:
        print(f"WARNING: {warn}", file=sys.stderr)
    return 0


def _cmd_sync(vault_dir: Path, args: argparse.Namespace) -> int:
    manifest = load_manifest(vault_dir)
    res = apply_sync(
        vault_dir,
        manifest,
        scope=args.scope,
        dry_run=args.dry_run,
        force=args.force,
        prune=args.prune,
    )
    prefix = "[dry-run] " if res.dry_run else ""
    for rec in res.records:
        if rec.action == "UP_TO_DATE":
            continue
        tools_str = ",".join(rec.tools)
        extra = " (forced)" if rec.forced else ""
        detail = f" - {rec.detail}" if rec.detail else ""
        print(f"{prefix}{rec.action}{extra}: {rec.dst} [{rec.scope}:{tools_str}]{detail}")

    for warn in res.warnings:
        print(f"WARNING: {warn}", file=sys.stderr)

    print(
        f"{prefix}Summary: "
        f"CREATE={res.count('CREATE')} "
        f"UPDATE={res.count('UPDATE')} "
        f"UP_TO_DATE={res.count('UP_TO_DATE')} "
        f"CONFLICT={res.count('CONFLICT')} "
        f"PRUNE={res.count('PRUNE')} "
        f"PRUNE_CONFLICT={res.count('PRUNE_CONFLICT')}"
    )
    return 2 if res.has_conflicts else 0


def _cmd_diff(vault_dir: Path, args: argparse.Namespace) -> int:
    manifest = load_manifest(vault_dir)
    entries = diff_targets(vault_dir, manifest, scope=args.scope)
    if not entries:
        print("All targets match the vault.")
        return 0
    for entry in entries:
        sys.stdout.write(entry.diff_text)
        if not entry.diff_text.endswith("\n"):
            sys.stdout.write("\n")
    return 0


def _cmd_status(vault_dir: Path, args: argparse.Namespace) -> int:
    manifest = load_manifest(vault_dir)
    report = check_status(vault_dir, manifest, scope=args.scope)
    print(f"Vault: {report.vault_dir}")
    for sc in report.scopes:
        print(
            f"  [{sc.scope}] up_to_date={sc.up_to_date} "
            f"pending_update={sc.pending_update} "
            f"missing={sc.missing} "
            f"drift={sc.drift}"
        )
    if report.warnings:
        print("Warnings:")
        for warn in report.warnings:
            print(f"  - {warn}")
    return 0


def _cmd_detach(vault_dir: Path, args: argparse.Namespace) -> int:
    res = detach_project(
        vault_dir,
        project_id=args.project_id,
        clean=args.clean,
        force=args.force,
    )
    print(f"Detached project '{res.project_id}' from manifest.json (vault files preserved).")
    for path in res.removed_files:
        print(f"  REMOVED {path}")
    for path in res.skipped_conflicts:
        print(f"  SKIPPED (modified): {path}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        vault_dir = resolve_vault_dir(getattr(args, "vault", None))
        if args.command == "init":
            return _cmd_init(vault_dir)
        if args.command == "add":
            return _cmd_add(vault_dir, args)
        if args.command == "adopt-global":
            return _cmd_adopt_global(vault_dir, args)
        if args.command == "adopt":
            return _cmd_adopt(vault_dir, args)
        if args.command == "sync":
            return _cmd_sync(vault_dir, args)
        if args.command == "diff":
            return _cmd_diff(vault_dir, args)
        if args.command == "status":
            return _cmd_status(vault_dir, args)
        if args.command == "detach":
            return _cmd_detach(vault_dir, args)
        parser.error(f"Unknown command: {args.command}")
        return 1
    except (
        ManifestError,
        StateError,
        SyncError,
        AgentCodecError,
        ValueError,
        OSError,
        UnicodeDecodeError,
    ) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
