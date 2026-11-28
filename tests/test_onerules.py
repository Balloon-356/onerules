"""Comprehensive stdlib unittest suite for onerules."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
try:
    import tomllib
except ImportError:  # Python 3.10 fallback
    tomllib = None  # type: ignore[assignment]
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import onerules.agents_codec as agents_codec
from onerules.agents_codec import (
    AgentCodecError,
    _parse_yaml_mapping,
    compile_agent_toml,
    parse_agent_markdown,
    rewrite_frontmatter_name,
)
from onerules.catalog import (
    _read_safe_rule_info,
    render_dashboard_html,
    render_skills_catalog,
    write_dashboard_html,
    write_skills_catalog,
)
from onerules.checker import (
    ANTIGRAVITY_RULE_MAX_BYTES,
    CODEX_DOC_MAX_BYTES,
    check_status,
    find_git_root,
)
from onerules.manifest import (
    AssetMount,
    ManifestError,
    default_manifest,
    load_manifest,
    parse_manifest,
    resolve_vault_subpath,
    save_manifest,
    validate_asset_name,
    validate_project_id,
)
from onerules.paths import resolve_vault_dir
from onerules.state import StateError, load_state, sha256_file
from onerules.syncer import (
    SyncError,
    add_project,
    adopt_global,
    adopt_project,
    apply_sync,
    build_sync_plan,
    detach_project,
    diff_targets,
    init_vault,
    mount_asset,
    unmount_asset,
)
from onerules.templates import GLOBAL_ONERULES_SNIPPET


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    """Return {rel_posix_path: file_bytes} for all regular files under root."""
    out: dict[str, bytes] = {}
    if not root.exists():
        return out
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for fname in sorted(filenames):
            fpath = Path(dirpath) / fname
            rel = fpath.relative_to(root).as_posix()
            out[rel] = fpath.read_bytes()
    return out


class IsolatedEnvTestCase(unittest.TestCase):
    """Base TestCase that isolates HOME and ONERULES_HOME in a temporary directory."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="onerules-test-")
        self.root = Path(self._tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir(parents=True, exist_ok=True)
        self.vault = self.root / "vault"

        env_patch = {"HOME": str(self.home)}
        self._env_patcher = mock.patch.dict(os.environ, env_patch, clear=False)
        self._env_patcher.start()
        self._orig_onerules_home = os.environ.pop("ONERULES_HOME", None)

    def tearDown(self) -> None:
        if self._orig_onerules_home is not None:
            os.environ["ONERULES_HOME"] = self._orig_onerules_home
        else:
            os.environ.pop("ONERULES_HOME", None)
        self._env_patcher.stop()
        self._tmp.cleanup()

    def run_cli(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["HOME"] = str(self.home)
        env.pop("ONERULES_HOME", None)
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = (
            f"{REPO_ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(REPO_ROOT)
        )
        return subprocess.run(
            [sys.executable, "-m", "onerules", *args],
            cwd=str(cwd or self.root),
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )


class TestInitAndTemplates(IsolatedEnvTestCase):
    def test_init_creates_structure_manifest_and_snippet(self) -> None:
        res = init_vault(self.vault)
        self.assertEqual(res.vault_dir, self.vault)

        for rel in (
            "global",
            "global/skills",
            "global/agents",
            "projects",
            "backups",
            "manifest.json",
            "global/AGENTS.md",
        ):
            self.assertTrue((self.vault / rel).exists(), f"Missing {rel}")

        manifest = load_manifest(self.vault)
        self.assertEqual(manifest.version, 1)
        self.assertEqual(manifest.tools, ["claude", "codex", "antigravity"])
        self.assertEqual(manifest.projects, {})

        global_rules = (self.vault / "global" / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn(GLOBAL_ONERULES_SNIPPET, global_rules)

    def test_init_is_idempotent_and_preserves_edits(self) -> None:
        init_vault(self.vault)
        rules_path = self.vault / "global" / "AGENTS.md"
        manifest_path = self.vault / "manifest.json"

        custom_rules = "# Custom Global Rules\nDo not overwrite me.\n"
        rules_path.write_text(custom_rules, encoding="utf-8")

        manifest = load_manifest(self.vault)
        manifest.tools = ["claude", "codex"]
        save_manifest(self.vault, manifest)
        manifest_before = manifest_path.read_text(encoding="utf-8")

        res2 = init_vault(self.vault)
        self.assertIn(manifest_path, res2.skipped)
        self.assertIn(rules_path, res2.skipped)
        self.assertEqual(rules_path.read_text(encoding="utf-8"), custom_rules)
        self.assertEqual(manifest_path.read_text(encoding="utf-8"), manifest_before)


class TestSyncAndDeduplication(IsolatedEnvTestCase):
    def test_one_way_sync_global_and_project_with_dedup_and_skills(self) -> None:
        init_vault(self.vault)
        proj_dir = self.root / "myproj"
        proj_dir.mkdir()
        add_project(self.vault, proj_dir, name="myproj")

        # Global rules, skill (nested + executable + ignored files), agent
        (self.vault / "global" / "AGENTS.md").write_text("# Global V1\n", encoding="utf-8")

        g_skill = self.vault / "global" / "skills" / "my-skill"
        (g_skill / "scripts").mkdir(parents=True)
        (g_skill / "references").mkdir(parents=True)
        (g_skill / "__pycache__").mkdir(parents=True)
        (g_skill / "SKILL.md").write_text("---\nname: my-skill\n---\nBody\n", encoding="utf-8")
        script = g_skill / "scripts" / "run.sh"
        script.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
        os.chmod(script, 0o755)
        ref = g_skill / "references" / "guide.md"
        ref.write_text("Guide\n", encoding="utf-8")
        os.chmod(ref, 0o644)
        (g_skill / ".DS_Store").write_bytes(b"junk")
        (g_skill / "__pycache__" / "mod.cpython-312.pyc").write_bytes(b"pyc")
        (g_skill / "extra.pyc").write_bytes(b"pyc2")

        (self.vault / "global" / "agents" / "reviewer.md").write_text(
            "---\nname: reviewer\ndescription: Reviews code\nmodel: claude-opus-4\n---\nCheck bugs.\n",
            encoding="utf-8",
        )

        # Project rules, skill, agent
        (self.vault / "projects" / "myproj" / "AGENTS.md").write_text(
            "# Project V1\n", encoding="utf-8"
        )
        p_skill = self.vault / "projects" / "myproj" / "skills" / "proj-skill"
        (p_skill / "scripts").mkdir(parents=True)
        (p_skill / "SKILL.md").write_text("Proj skill\n", encoding="utf-8")
        p_script = p_skill / "scripts" / "check.py"
        p_script.write_text("#!/usr/bin/env python3\nprint('ok')\n", encoding="utf-8")
        os.chmod(p_script, 0o755)

        (self.vault / "projects" / "myproj" / "agents" / "auditor.md").write_text(
            "---\nname: auditor\ndescription: Audits repo\n---\nAudit carefully.\n",
            encoding="utf-8",
        )

        # Untouched sibling directories/files that must survive sync
        codex_sys = self.home / ".codex" / "skills" / ".system" / "builtin.txt"
        codex_sys.parent.mkdir(parents=True)
        codex_sys.write_text("keep-system", encoding="utf-8")
        claude_trash = self.home / ".claude" / "skills" / ".trash" / "old.md"
        claude_trash.parent.mkdir(parents=True)
        claude_trash.write_text("keep-trash", encoding="utf-8")
        proj_sibling = proj_dir / ".agents" / "skills" / "unmanaged-skill" / "SKILL.md"
        proj_sibling.parent.mkdir(parents=True)
        proj_sibling.write_text("keep-unmanaged", encoding="utf-8")

        manifest = load_manifest(self.vault)
        plan = build_sync_plan(self.vault, manifest)

        # Verify deduplicated project targets: AGENTS.md and .agents/skills/... have tools=["codex", "antigravity"]
        by_dst = {str(item.dst): item for item in plan.items}
        proj_agents_md = str((proj_dir / "AGENTS.md").resolve())
        self.assertIn(proj_agents_md, by_dst)
        self.assertEqual(by_dst[proj_agents_md].tools, ["codex", "antigravity"])
        proj_shared_skill = str((proj_dir / ".agents" / "skills" / "proj-skill" / "SKILL.md").resolve())
        self.assertIn(proj_shared_skill, by_dst)
        self.assertEqual(by_dst[proj_shared_skill].tools, ["codex", "antigravity"])

        res = apply_sync(self.vault, manifest)
        self.assertFalse(res.has_conflicts)

        # Global rules targets
        self.assertEqual((self.home / ".claude" / "CLAUDE.md").read_text(encoding="utf-8"), "# Global V1\n")
        self.assertEqual((self.home / ".codex" / "AGENTS.md").read_text(encoding="utf-8"), "# Global V1\n")
        self.assertEqual((self.home / ".gemini" / "AGENTS.md").read_text(encoding="utf-8"), "# Global V1\n")

        # Global skills distributed to all 3 tools, executable bit preserved, ignored entries skipped
        for root in (
            self.home / ".claude" / "skills" / "my-skill",
            self.home / ".codex" / "skills" / "my-skill",
            self.home / ".gemini" / "config" / "skills" / "my-skill",
        ):
            self.assertTrue((root / "SKILL.md").is_file())
            self.assertTrue((root / "references" / "guide.md").is_file())
            dst_script = root / "scripts" / "run.sh"
            self.assertTrue(dst_script.is_file())
            self.assertTrue(bool(dst_script.stat().st_mode & stat.S_IXUSR))
            self.assertFalse(bool((root / "references" / "guide.md").stat().st_mode & stat.S_IXUSR))
            self.assertFalse((root / ".DS_Store").exists())
            self.assertFalse((root / "__pycache__").exists())
            self.assertFalse((root / "extra.pyc").exists())

        # Global agents: .md for Claude & Antigravity, valid .toml for Codex
        raw_agent = (self.vault / "global" / "agents" / "reviewer.md").read_text(encoding="utf-8")
        self.assertEqual(
            (self.home / ".claude" / "agents" / "reviewer.md").read_text(encoding="utf-8"),
            raw_agent,
        )
        self.assertEqual(
            (self.home / ".gemini" / "config" / "agents" / "reviewer.md").read_text(encoding="utf-8"),
            raw_agent,
        )
        codex_toml = (self.home / ".codex" / "agents" / "reviewer.toml").read_text(encoding="utf-8")
        self.assertIn('name = "reviewer"', codex_toml)
        self.assertNotIn("claude-opus-4", codex_toml)
        if tomllib is not None:
            parsed = tomllib.loads(codex_toml)
            self.assertEqual(parsed["name"], "reviewer")
            self.assertEqual(parsed["description"], "Reviews code")
            self.assertNotIn("model", parsed)
            self.assertEqual(parsed["developer_instructions"], "Check bugs.\n")

        # Project targets
        self.assertEqual((proj_dir / "CLAUDE.md").read_text(encoding="utf-8"), "# Project V1\n")
        self.assertEqual((proj_dir / "AGENTS.md").read_text(encoding="utf-8"), "# Project V1\n")
        self.assertTrue((proj_dir / ".claude" / "skills" / "proj-skill" / "scripts" / "check.py").stat().st_mode & stat.S_IXUSR)
        self.assertTrue((proj_dir / ".agents" / "skills" / "proj-skill" / "scripts" / "check.py").stat().st_mode & stat.S_IXUSR)
        self.assertTrue((proj_dir / ".claude" / "agents" / "auditor.md").is_file())
        self.assertTrue((proj_dir / ".agents" / "agents" / "auditor.md").is_file())
        proj_toml_text = (proj_dir / ".codex" / "agents" / "auditor.toml").read_text(encoding="utf-8")
        self.assertIn('name = "auditor"', proj_toml_text)
        if tomllib is not None:
            proj_toml = tomllib.loads(proj_toml_text)
            self.assertEqual(proj_toml["name"], "auditor")

        # Sibling dirs preserved
        self.assertEqual(codex_sys.read_text(encoding="utf-8"), "keep-system")
        self.assertEqual(claude_trash.read_text(encoding="utf-8"), "keep-trash")
        self.assertEqual(proj_sibling.read_text(encoding="utf-8"), "keep-unmanaged")


class TestOneWayInvariant(IsolatedEnvTestCase):
    def test_vault_never_modified_by_sync_force_diff_or_status(self) -> None:
        init_vault(self.vault)
        proj_dir = self.root / "proj"
        proj_dir.mkdir()
        add_project(self.vault, proj_dir, name="proj")
        (self.vault / "global" / "AGENTS.md").write_text("# Global Truth\n", encoding="utf-8")
        (self.vault / "projects" / "proj" / "AGENTS.md").write_text("# Proj Truth\n", encoding="utf-8")
        (self.vault / "global" / "agents" / "helper.md").write_text(
            "---\nname: helper\ndescription: Helps\n---\nDo work.\n", encoding="utf-8"
        )

        global_snap = _snapshot_tree(self.vault / "global")
        proj_snap = _snapshot_tree(self.vault / "projects")

        manifest = load_manifest(self.vault)
        apply_sync(self.vault, manifest)

        # Introduce local drift at targets
        (self.home / ".claude" / "CLAUDE.md").write_text("# Local Edit!\n", encoding="utf-8")
        (proj_dir / "AGENTS.md").write_text("# Local Proj Edit!\n", encoding="utf-8")

        diff_targets(self.vault, manifest)
        check_status(self.vault, manifest)
        apply_sync(self.vault, manifest)  # conflicts
        apply_sync(self.vault, manifest, force=True)

        self.assertEqual(_snapshot_tree(self.vault / "global"), global_snap)
        self.assertEqual(_snapshot_tree(self.vault / "projects"), proj_snap)


class TestConflictDriftDryRunAndScope(IsolatedEnvTestCase):
    def test_preexisting_unmanaged_file_conflict_and_exit_code_2(self) -> None:
        init_vault(self.vault)
        (self.vault / "global" / "AGENTS.md").write_text("# Vault Global\n", encoding="utf-8")
        unmanaged = self.home / ".claude" / "CLAUDE.md"
        unmanaged.parent.mkdir(parents=True)
        unmanaged.write_text("# Existing Unmanaged\n", encoding="utf-8")

        cp = self.run_cli("--vault", str(self.vault), "sync")
        self.assertEqual(cp.returncode, 2, msg=cp.stdout + cp.stderr)
        self.assertIn("CONFLICT=1", cp.stdout)
        self.assertEqual(unmanaged.read_text(encoding="utf-8"), "# Existing Unmanaged\n")
        # Other targets without conflicts were created
        self.assertEqual((self.home / ".codex" / "AGENTS.md").read_text(encoding="utf-8"), "# Vault Global\n")

    def test_local_drift_conflict_diff_and_force_overwrite(self) -> None:
        init_vault(self.vault)
        (self.vault / "global" / "AGENTS.md").write_text("# Vault V1\n", encoding="utf-8")
        self.assertEqual(self.run_cli("--vault", str(self.vault), "sync").returncode, 0)

        target = self.home / ".codex" / "AGENTS.md"
        target.write_text("# Locally Edited\n", encoding="utf-8")

        cp_conflict = self.run_cli("--vault", str(self.vault), "sync")
        self.assertEqual(cp_conflict.returncode, 2)
        self.assertEqual(target.read_text(encoding="utf-8"), "# Locally Edited\n")

        cp_diff = self.run_cli("--vault", str(self.vault), "diff")
        self.assertEqual(cp_diff.returncode, 0)
        self.assertIn("-# Locally Edited", cp_diff.stdout)
        self.assertIn("+# Vault V1", cp_diff.stdout)

        cp_force = self.run_cli("--vault", str(self.vault), "sync", "--force")
        self.assertEqual(cp_force.returncode, 0)
        self.assertEqual(target.read_text(encoding="utf-8"), "# Vault V1\n")

    def test_untouched_target_updates_cleanly_without_force(self) -> None:
        init_vault(self.vault)
        rules = self.vault / "global" / "AGENTS.md"
        rules.write_text("# Vault V1\n", encoding="utf-8")
        manifest = load_manifest(self.vault)
        apply_sync(self.vault, manifest)

        rules.write_text("# Vault V2\n", encoding="utf-8")
        res = apply_sync(self.vault, manifest)
        self.assertFalse(res.has_conflicts)
        self.assertEqual(res.count("UPDATE"), 3)
        self.assertEqual((self.home / ".claude" / "CLAUDE.md").read_text(encoding="utf-8"), "# Vault V2\n")

    def test_dry_run_makes_zero_filesystem_or_state_changes(self) -> None:
        init_vault(self.vault)
        (self.vault / "global" / "AGENTS.md").write_text("# Vault V1\n", encoding="utf-8")
        state_file = self.vault / ".state.json"
        self.assertFalse(state_file.exists())

        res = apply_sync(self.vault, load_manifest(self.vault), dry_run=True)
        self.assertEqual(res.count("CREATE"), 3)
        self.assertFalse(state_file.exists())
        self.assertFalse((self.home / ".claude" / "CLAUDE.md").exists())
        self.assertFalse((self.home / ".codex" / "AGENTS.md").exists())
        self.assertFalse((self.home / ".gemini" / "AGENTS.md").exists())

        # Now do real sync, then edit vault and dry-run again: state must not change
        apply_sync(self.vault, load_manifest(self.vault), dry_run=False)
        state_bytes = state_file.read_bytes()
        (self.vault / "global" / "AGENTS.md").write_text("# Vault V2\n", encoding="utf-8")
        res2 = apply_sync(self.vault, load_manifest(self.vault), dry_run=True)
        self.assertEqual(res2.count("UPDATE"), 3)
        self.assertEqual(state_file.read_bytes(), state_bytes)
        self.assertEqual((self.home / ".claude" / "CLAUDE.md").read_text(encoding="utf-8"), "# Vault V1\n")

    def test_scope_isolation_global_vs_project(self) -> None:
        init_vault(self.vault)
        proj_a = self.root / "proj_a"
        proj_b = self.root / "proj_b"
        proj_a.mkdir()
        proj_b.mkdir()
        add_project(self.vault, proj_a, name="proj_a")
        add_project(self.vault, proj_b, name="proj_b")

        manifest = load_manifest(self.vault)
        apply_sync(self.vault, manifest, scope="proj_a")
        self.assertTrue((proj_a / "CLAUDE.md").exists())
        self.assertFalse((proj_b / "CLAUDE.md").exists())
        self.assertFalse((self.home / ".claude" / "CLAUDE.md").exists())

        apply_sync(self.vault, manifest, scope="global")
        self.assertTrue((self.home / ".claude" / "CLAUDE.md").exists())
        self.assertFalse((proj_b / "CLAUDE.md").exists())

        with self.assertRaises(SyncError):
            apply_sync(self.vault, manifest, scope="nonexistent")


class TestSymlinkSafety(IsolatedEnvTestCase):
    def test_symlink_at_destination_is_conflict_and_force_replaces_without_touching_external(self) -> None:
        init_vault(self.vault)
        (self.vault / "global" / "AGENTS.md").write_text("# Vault Rule\n", encoding="utf-8")

        external_file = self.root / "external_secret.txt"
        external_file.write_text("DO NOT MODIFY EXTERNAL\n", encoding="utf-8")

        dst = self.home / ".claude" / "CLAUDE.md"
        dst.parent.mkdir(parents=True)
        dst.symlink_to(external_file)

        # Also test a dangling symlink at codex target
        dangling_dst = self.home / ".codex" / "AGENTS.md"
        dangling_dst.parent.mkdir(parents=True)
        dangling_dst.symlink_to(self.root / "does_not_exist.txt")

        manifest = load_manifest(self.vault)
        res = apply_sync(self.vault, manifest)
        self.assertTrue(res.has_conflicts)
        self.assertEqual(res.count("CONFLICT"), 2)
        self.assertTrue(dst.is_symlink())
        self.assertTrue(dangling_dst.is_symlink())
        self.assertEqual(external_file.read_text(encoding="utf-8"), "DO NOT MODIFY EXTERNAL\n")

        # diff reports SYMLINK
        diffs = diff_targets(self.vault, manifest)
        statuses = {d.dst: d.status for d in diffs}
        self.assertEqual(statuses[dst.resolve() if not dst.is_symlink() else Path(os.path.abspath(dst))], "SYMLINK")

        # --force replaces symlinks with regular files and leaves external file untouched
        res_force = apply_sync(self.vault, manifest, force=True)
        self.assertFalse(res_force.has_conflicts)
        self.assertFalse(dst.is_symlink())
        self.assertFalse(dangling_dst.is_symlink())
        self.assertEqual(dst.read_text(encoding="utf-8"), "# Vault Rule\n")
        self.assertEqual(dangling_dst.read_text(encoding="utf-8"), "# Vault Rule\n")
        self.assertEqual(external_file.read_text(encoding="utf-8"), "DO NOT MODIFY EXTERNAL\n")


class TestPruneSafety(IsolatedEnvTestCase):
    def test_prune_removes_unmodified_orphans_cleans_empty_subdirs_and_protects_roots_and_drift(self) -> None:
        init_vault(self.vault)
        proj_dir = self.root / "proj"
        proj_dir.mkdir()
        add_project(self.vault, proj_dir, name="proj")

        # Create skill with nested subdir and agent in vault
        skill_dir = self.vault / "projects" / "proj" / "skills" / "temp-skill" / "sub"
        skill_dir.mkdir(parents=True)
        (skill_dir / "helper.sh").write_text("echo 1\n", encoding="utf-8")
        (self.vault / "projects" / "proj" / "skills" / "temp-skill" / "SKILL.md").write_text(
            "skill\n", encoding="utf-8"
        )
        agent_src = self.vault / "projects" / "proj" / "agents" / "temp-agent.md"
        agent_src.write_text("---\nname: temp-agent\ndescription: temp\n---\nBody\n", encoding="utf-8")

        manifest = load_manifest(self.vault)
        apply_sync(self.vault, manifest)

        # Sibling unmanaged file in .claude/agents/ must NEVER be pruned
        sibling_agent = proj_dir / ".claude" / "agents" / "keep-me.md"
        sibling_agent.write_text("keep\n", encoding="utf-8")

        # Locally edit one orphaned file (.agents/skills/temp-skill/SKILL.md)
        edited_orphan = proj_dir / ".agents" / "skills" / "temp-skill" / "SKILL.md"
        edited_orphan.write_text("LOCALLY MODIFIED\n", encoding="utf-8")

        # Remove skill and agent from vault
        import shutil

        shutil.rmtree(self.vault / "projects" / "proj" / "skills" / "temp-skill")
        agent_src.unlink()

        # First prune without --force: unmodified orphans removed, edited orphan -> PRUNE_CONFLICT
        res = apply_sync(self.vault, manifest, prune=True)
        self.assertTrue(res.has_conflicts)
        self.assertGreaterEqual(res.count("PRUNE"), 1)
        self.assertEqual(res.count("PRUNE_CONFLICT"), 1)

        # Unmodified claude skill dir & empty nested subdirs cleaned up, protected roots kept
        self.assertFalse((proj_dir / ".claude" / "skills" / "temp-skill").exists())
        self.assertTrue((proj_dir / ".claude" / "skills").is_dir())
        self.assertTrue((proj_dir / ".codex" / "agents").is_dir())
        self.assertTrue((proj_dir / ".agents" / "agents").is_dir())
        self.assertFalse((proj_dir / ".codex" / "agents" / "temp-agent.toml").exists())
        self.assertTrue(sibling_agent.is_file())
        self.assertTrue(edited_orphan.is_file())

        # Now prune with --force removes the modified orphan and cleans its empty parent dir
        res_force = apply_sync(self.vault, manifest, prune=True, force=True)
        self.assertFalse(res_force.has_conflicts)
        self.assertFalse(edited_orphan.exists())
        self.assertFalse((proj_dir / ".agents" / "skills" / "temp-skill").exists())
        self.assertTrue((proj_dir / ".agents" / "skills").is_dir())


class TestAgentsCodec(unittest.TestCase):
    def test_standard_frontmatter_and_model_isolation(self) -> None:
        md = (
            "---\n"
            "name: code-reviewer\n"
            "description: Reviews PRs for correctness\n"
            "model: claude-opus-4\n"
            "tools: [Read, Grep]\n"
            "---\n"
            "Review every line carefully.\n"
        )
        spec = parse_agent_markdown(md, fallback_name="fallback")
        self.assertEqual(spec.name, "code-reviewer")
        self.assertEqual(spec.description, "Reviews PRs for correctness")
        self.assertIsNone(spec.model)

        toml_text = compile_agent_toml(spec, "global/agents/code-reviewer.md")
        self.assertNotIn("claude-opus-4", toml_text)
        self.assertIn('name = "code-reviewer"', toml_text)
        if tomllib is not None:
            parsed = tomllib.loads(toml_text)
            self.assertEqual(parsed["name"], "code-reviewer")
            self.assertEqual(parsed["description"], "Reviews PRs for correctness")
            self.assertNotIn("model", parsed)
            self.assertEqual(parsed["developer_instructions"], "Review every line carefully.\n")

    def test_explicit_codex_block_emitted(self) -> None:
        md = (
            "---\n"
            "name: deep-auditor\n"
            "description: Deep security audit\n"
            "model: claude-sonnet-4\n"
            "codex:\n"
            "  model: gpt-5.3-codex\n"
            "  model_reasoning_effort: high\n"
            "---\n"
            "Find vulnerabilities.\n"
        )
        spec = parse_agent_markdown(md, fallback_name="deep-auditor")
        self.assertEqual(spec.model, "gpt-5.3-codex")
        self.assertEqual(spec.model_reasoning_effort, "high")

        toml_text = compile_agent_toml(spec, "global/agents/deep-auditor.md")
        self.assertNotIn("claude-sonnet-4", toml_text)
        self.assertIn('model = "gpt-5.3-codex"', toml_text)
        if tomllib is not None:
            parsed = tomllib.loads(toml_text)
            self.assertEqual(parsed["model"], "gpt-5.3-codex")
            self.assertEqual(parsed["model_reasoning_effort"], "high")

    def test_missing_frontmatter_fallback(self) -> None:
        md = "# Plain Agent\nJust follow instructions.\n"
        spec = parse_agent_markdown(md, fallback_name="plain-agent")
        self.assertEqual(spec.name, "plain-agent")
        self.assertEqual(spec.description, "")
        toml_text = compile_agent_toml(spec, "global/agents/plain-agent.md")
        self.assertIn('name = "plain-agent"', toml_text)
        if tomllib is not None:
            parsed = tomllib.loads(toml_text)
            self.assertEqual(parsed["name"], "plain-agent")
            self.assertEqual(parsed["description"], "")
            self.assertEqual(parsed["developer_instructions"], md)

    def test_quoted_and_multiline_block_descriptions(self) -> None:
        md_folded = (
            "---\n"
            "name: \"quoted\\\"name\"\n"
            "description: >-\n"
            "  Line one of description\n"
            "  continues on line two.\n"
            "\n"
            "  Second paragraph.\n"
            "---\n"
            "Body.\n"
        )
        spec_folded = parse_agent_markdown(md_folded, fallback_name="x")
        self.assertEqual(spec_folded.name, 'quoted"name')
        self.assertEqual(
            spec_folded.description,
            "Line one of description continues on line two.\nSecond paragraph.",
        )
        toml_folded = compile_agent_toml(spec_folded, "a.md")
        if tomllib is not None:
            parsed_folded = tomllib.loads(toml_folded)
            self.assertEqual(parsed_folded["description"], spec_folded.description)

        md_literal = (
            "---\n"
            "name: 'single''quoted'\n"
            "description: |\n"
            "  Line 1\n"
            "  Line 2\n"
            "---\n"
            "Body.\n"
        )
        spec_lit = parse_agent_markdown(md_literal, fallback_name="x")
        self.assertEqual(spec_lit.name, "single'quoted")
        self.assertEqual(spec_lit.description, "Line 1\nLine 2\n")
        toml_lit = compile_agent_toml(spec_lit, "b.md")
        if tomllib is not None:
            parsed_lit = tomllib.loads(toml_lit)
            self.assertEqual(parsed_lit["description"], "Line 1\nLine 2\n")

    def test_tricky_body_triple_quotes_backslashes_quotes_and_unicode_roundtrip(self) -> None:
        tricky_body = (
            'Intro with 中文字符 and emoji 🚀\n'
            'Path: C:\\Users\\test\\new_dir\\file.txt and regex \\d+\\s*\n'
            'Code block:\n'
            '```python\n'
            'doc = """triple quoted docstring"""\n'
            'four = """"four quotes""""\n'
            '```\n'
            'Ending with a quote "'
        )
        md = "---\nname: tricky\ndescription: Handles \"quotes\" & 中文\n---\n" + tricky_body
        spec = parse_agent_markdown(md, fallback_name="tricky")
        toml_text = compile_agent_toml(spec, "global/agents/tricky.md")
        self.assertIn('name = "tricky"', toml_text)
        if tomllib is not None:
            parsed = tomllib.loads(toml_text)
            self.assertEqual(parsed["name"], "tricky")
            self.assertEqual(parsed["description"], 'Handles "quotes" & 中文')
            self.assertEqual(parsed["developer_instructions"], tricky_body)

    def test_empty_body_bom_crlf_and_trailing_backslash_quote_roundtrip(self) -> None:
        for body in ("", '"', '""', '"""', 'ends with \\', 'ends with \\"', 'line1\tcol2'):
            raw_md = "\ufeff---\r\nname: edge\r\ndescription: >\r\n  Folded line\r\n---\r\n" + body.replace("\n", "\r\n")
            spec = parse_agent_markdown(raw_md, fallback_name="edge")
            toml_text = compile_agent_toml(spec, "global/agents/edge.md")
            self.assertIn('name = "edge"', toml_text)
            if tomllib is not None:
                parsed = tomllib.loads(toml_text)
                self.assertEqual(parsed["description"], "Folded line\n")
                self.assertEqual(parsed["developer_instructions"], body)


class TestAdoptAndDetach(IsolatedEnvTestCase):
    def test_adopt_global_backup_symlink_deref_and_remove_legacy_flag(self) -> None:
        legacy = self.home / "CLAUDE.md"
        legacy.write_text("# Legacy Global Rules\n", encoding="utf-8")

        # Skill containing a symlinked file (should be dereferenced when copied)
        external_doc = self.root / "shared_doc.md"
        external_doc.write_text("Dereferenced content\n", encoding="utf-8")
        src_skill = self.home / ".claude" / "skills" / "my-skill"
        src_skill.mkdir(parents=True)
        (src_skill / "SKILL.md").write_text("Skill\n", encoding="utf-8")
        (src_skill / "linked.md").symlink_to(external_doc)

        # Without --remove-legacy, ~/CLAUDE.md stays intact
        res1 = adopt_global(
            self.vault,
            include_skills=True,
            append_snippet=True,
            remove_legacy=False,
        )
        self.assertTrue(res1.imported_rules)
        self.assertFalse(res1.removed_legacy)
        self.assertIsNotNone(res1.backup_dir)
        self.assertTrue((res1.backup_dir / "CLAUDE.md").is_file())
        self.assertTrue(legacy.exists())
        self.assertIn("my-skill", res1.imported_skills)

        vault_skill_link = self.vault / "global" / "skills" / "my-skill" / "linked.md"
        self.assertTrue(vault_skill_link.is_file())
        self.assertFalse(vault_skill_link.is_symlink())
        self.assertEqual(vault_skill_link.read_text(encoding="utf-8"), "Dereferenced content\n")

        vault_rules = (self.vault / "global" / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("# Legacy Global Rules", vault_rules)
        self.assertIn(GLOBAL_ONERULES_SNIPPET, vault_rules)

        # Refuses overwrite without --force
        with self.assertRaises(SyncError):
            adopt_global(self.vault, remove_legacy=True, force=False)
        self.assertTrue(legacy.exists())

        # With --force --remove-legacy, removes ~/CLAUDE.md after backup
        res2 = adopt_global(self.vault, remove_legacy=True, force=True)
        self.assertTrue(res2.removed_legacy)
        self.assertFalse(legacy.exists())

    def test_adopt_project_auto_conflict_and_from_selection(self) -> None:
        init_vault(self.vault)
        proj = self.root / "app"
        proj.mkdir()
        (proj / "AGENTS.md").write_text("# From AGENTS\n", encoding="utf-8")
        (proj / "CLAUDE.md").write_text("# From CLAUDE\n", encoding="utf-8")

        # --from auto refuses when AGENTS.md and CLAUDE.md differ
        with self.assertRaises(SyncError):
            adopt_project(self.vault, proj, name="app", from_source="auto")

        # --from claude succeeds and creates backup of both files
        res = adopt_project(self.vault, proj, name="app", from_source="claude")
        self.assertEqual(res.source_used, "CLAUDE.md")
        self.assertTrue((res.backup_dir / "AGENTS.md").is_file())
        self.assertTrue((res.backup_dir / "CLAUDE.md").is_file())
        self.assertEqual(
            (self.vault / "projects" / "app" / "AGENTS.md").read_text(encoding="utf-8"),
            "# From CLAUDE\n",
        )

        # --from agents with --force switches to AGENTS.md
        res2 = adopt_project(self.vault, proj, name="app", from_source="agents", force=True)
        self.assertEqual(res2.source_used, "AGENTS.md")
        self.assertEqual(
            (self.vault / "projects" / "app" / "AGENTS.md").read_text(encoding="utf-8"),
            "# From AGENTS\n",
        )

    def test_adopt_project_with_skills_and_agents(self) -> None:
        init_vault(self.vault)
        proj = self.root / "richapp"
        (proj / ".claude" / "skills" / "local-sk").mkdir(parents=True)
        (proj / ".claude" / "skills" / "local-sk" / "SKILL.md").write_text("sk\n", encoding="utf-8")
        (proj / ".agents" / "agents").mkdir(parents=True)
        (proj / ".agents" / "agents" / "local-ag.md").write_text(
            "---\nname: local-ag\ndescription: Local\n---\nDo it.\n", encoding="utf-8"
        )
        (proj / "AGENTS.md").write_text("# Rich\n", encoding="utf-8")

        res = adopt_project(
            self.vault,
            proj,
            name="richapp",
            include_skills=True,
            include_agents=True,
        )
        self.assertEqual(res.imported_skills, ["local-sk"])
        self.assertEqual(res.imported_agents, ["local-ag"])
        self.assertTrue((self.vault / "projects" / "richapp" / "skills" / "local-sk" / "SKILL.md").is_file())
        self.assertTrue((self.vault / "projects" / "richapp" / "agents" / "local-ag.md").is_file())

    def test_detach_and_detach_clean_protects_local_edits(self) -> None:
        init_vault(self.vault)
        proj = self.root / "svc"
        proj.mkdir()
        add_project(self.vault, proj, name="svc")
        (self.vault / "projects" / "svc" / "AGENTS.md").write_text("# SVC Rules\n", encoding="utf-8")
        (self.vault / "projects" / "svc" / "agents" / "bot.md").write_text(
            "---\nname: bot\ndescription: Bot\n---\nRun.\n", encoding="utf-8"
        )
        apply_sync(self.vault, load_manifest(self.vault), scope="svc")

        # Edit CLAUDE.md locally, leave AGENTS.md and agent files untouched
        (proj / "CLAUDE.md").write_text("# Edited locally\n", encoding="utf-8")

        # Detach without --clean leaves target files and vault files untouched
        proj2 = self.root / "svc2"
        proj2.mkdir()
        add_project(self.vault, proj2, name="svc2")
        apply_sync(self.vault, load_manifest(self.vault), scope="svc2")
        res_noclean = detach_project(self.vault, "svc2", clean=False)
        self.assertEqual(res_noclean.removed_files, [])
        self.assertTrue((proj2 / "CLAUDE.md").exists())
        self.assertTrue((self.vault / "projects" / "svc2" / "AGENTS.md").exists())
        self.assertNotIn("svc2", load_manifest(self.vault).projects)

        # Detach --clean removes unmodified targets, skips locally edited CLAUDE.md, preserves vault
        res_clean = detach_project(self.vault, "svc", clean=True, force=False)
        self.assertNotIn("svc", load_manifest(self.vault).projects)
        self.assertTrue((self.vault / "projects" / "svc" / "AGENTS.md").exists())
        self.assertFalse((proj / "AGENTS.md").exists())
        self.assertFalse((proj / ".claude" / "agents" / "bot.md").exists())
        self.assertTrue((proj / "CLAUDE.md").exists())
        self.assertIn(Path(os.path.abspath(proj / "CLAUDE.md")), res_clean.skipped_conflicts)
        # Protected root .claude/agents remains
        self.assertTrue((proj / ".claude" / "agents").is_dir())


class TestStatusAndDiagnostics(IsolatedEnvTestCase):
    def test_status_exits_0_with_drift(self) -> None:
        init_vault(self.vault)
        apply_sync(self.vault, load_manifest(self.vault))
        (self.home / ".claude" / "CLAUDE.md").write_text("# Drift!\n", encoding="utf-8")

        cp = self.run_cli("--vault", str(self.vault), "status")
        self.assertEqual(cp.returncode, 0)
        self.assertIn("drift=1", cp.stdout)

    def test_size_warnings_exact_boundaries(self) -> None:
        init_vault(self.vault)
        proj = self.root / "sized"
        proj.mkdir()
        add_project(self.vault, proj, name="sized")

        g_rules = self.vault / "global" / "AGENTS.md"
        p_rules = self.vault / "projects" / "sized" / "AGENTS.md"

        # Exactly at Antigravity limit (24,000) -> no warning
        g_rules.write_bytes(b"a" * ANTIGRAVITY_RULE_MAX_BYTES)
        p_rules.write_bytes(b"b" * (CODEX_DOC_MAX_BYTES - ANTIGRAVITY_RULE_MAX_BYTES))
        report_ok = check_status(self.vault, load_manifest(self.vault))
        self.assertFalse(any("Size warning" in w for w in report_ok.warnings))

        # 24,001 bytes in global -> Antigravity warning; combined = 32,769 -> Codex warning
        g_rules.write_bytes(b"a" * (ANTIGRAVITY_RULE_MAX_BYTES + 1))
        report_warn = check_status(self.vault, load_manifest(self.vault))
        self.assertTrue(any("Antigravity limit" in w for w in report_warn.warnings))
        self.assertTrue(any("Codex project_doc_max_bytes" in w for w in report_warn.warnings))

    def test_legacy_claude_md_warning(self) -> None:
        init_vault(self.vault)
        (self.home / "CLAUDE.md").write_text("# Legacy\n", encoding="utf-8")
        report = check_status(self.vault, load_manifest(self.vault))
        self.assertTrue(any("Legacy" in w and "CLAUDE.md" in w for w in report.warnings))

    def test_nested_project_warning_outside_vs_inside_shared_git_repo(self) -> None:
        init_vault(self.vault)
        parent = self.root / "workspace"
        child = parent / "packages" / "sub"
        child.mkdir(parents=True)
        add_project(self.vault, parent, name="parent")
        add_project(self.vault, child, name="child")

        # Isolate from any ambient .git above self.root (e.g. /tmp/.git on shared hosts)
        def scoped_find_git_root(path: Path) -> Path | None:
            found = find_git_root(path)
            if found is not None and not found.is_relative_to(self.root):
                return None
            return found

        with mock.patch("onerules.checker.find_git_root", side_effect=scoped_find_git_root):
            # Outside any Git repo -> warns
            report_nogit = check_status(self.vault, load_manifest(self.vault))
            self.assertTrue(any("Nested project warning" in w for w in report_nogit.warnings))

            # Shared Git repo at parent/.git -> no warning
            (parent / ".git").mkdir()
            report_shared_git = check_status(self.vault, load_manifest(self.vault))
            self.assertFalse(any("Nested project warning" in w for w in report_shared_git.warnings))

            # Nested separate Git repo at child/.git -> warns again because git roots differ
            (child / ".git").mkdir()
            report_split_git = check_status(self.vault, load_manifest(self.vault))
            self.assertTrue(any("Nested project warning" in w for w in report_split_git.warnings))

    def test_missing_project_directory_warning(self) -> None:
        init_vault(self.vault)
        proj = self.root / "ephemeral"
        proj.mkdir()
        add_project(self.vault, proj, name="ephemeral")
        proj.rmdir()

        report = check_status(self.vault, load_manifest(self.vault))
        self.assertTrue(any("does not exist" in w and "ephemeral" in w for w in report.warnings))


class TestSecurityAndGitBoundaries(IsolatedEnvTestCase):
    def test_manifest_rejects_traversal_invalid_tools_and_invalid_project_ids(self) -> None:
        init_vault(self.vault)

        with self.assertRaises(ManifestError):
            resolve_vault_subpath(self.vault, "../outside.md", "test")
        with self.assertRaises(ManifestError):
            resolve_vault_subpath(self.vault, "/etc/passwd", "test")
        with self.assertRaises(ManifestError):
            resolve_vault_subpath(self.vault, ".", "test")

        for bad_id in ("", ".", "..", "bad/id", "bad id", "a:b"):
            with self.assertRaises(ManifestError):
                validate_project_id(bad_id)

        raw = {
            "version": 1,
            "tools": ["claude", "unknown_tool"],
            "global": {
                "rules": "global/AGENTS.md",
                "skills_dir": "global/skills",
                "agents_dir": "global/agents",
            },
            "projects": {},
        }
        with self.assertRaises(ManifestError):
            parse_manifest(raw, self.vault)

        raw_traversal = {
            "version": 1,
            "tools": ["claude"],
            "global": {
                "rules": "../../escape.md",
                "skills_dir": "global/skills",
                "agents_dir": "global/agents",
            },
            "projects": {},
        }
        with self.assertRaises(ManifestError):
            parse_manifest(raw_traversal, self.vault)

    def test_git_metadata_and_excludes_never_created_or_modified(self) -> None:
        repo = self.root / "gitrepo"
        repo.mkdir()
        subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)

        exclude_file = repo / ".git" / "info" / "exclude"
        exclude_before = exclude_file.read_bytes() if exclude_file.exists() else None
        gitignore_file = repo / ".gitignore"
        self.assertFalse(gitignore_file.exists())

        self.assertEqual(self.run_cli("--vault", str(self.vault), "init").returncode, 0)
        self.assertEqual(
            self.run_cli("--vault", str(self.vault), "add", str(repo), "--name", "gitrepo").returncode,
            0,
        )
        (self.vault / "projects" / "gitrepo" / "agents" / "sec.md").write_text(
            "---\nname: sec\ndescription: Security check\n---\nCheck.\n", encoding="utf-8"
        )
        self.assertEqual(
            self.run_cli("--vault", str(self.vault), "sync", "--scope", "gitrepo").returncode,
            0,
        )
        self.assertEqual(
            self.run_cli("--vault", str(self.vault), "status", "--scope", "gitrepo").returncode,
            0,
        )
        self.assertEqual(
            self.run_cli("--vault", str(self.vault), "diff", "--scope", "gitrepo").returncode,
            0,
        )
        self.assertEqual(
            self.run_cli("--vault", str(self.vault), "detach", "gitrepo", "--clean").returncode,
            0,
        )

        self.assertFalse(gitignore_file.exists())
        exclude_after = exclude_file.read_bytes() if exclude_file.exists() else None
        self.assertEqual(exclude_after, exclude_before)

    def test_cli_version_and_error_exit_codes(self) -> None:
        cp_ver = self.run_cli("--version")
        self.assertEqual(cp_ver.returncode, 0)
        self.assertIn("onerules", cp_ver.stdout)

        # Missing manifest -> exit code 1
        cp_err = self.run_cli("--vault", str(self.root / "missing-vault"), "status")
        self.assertEqual(cp_err.returncode, 1)
        self.assertIn("Error:", cp_err.stderr)

    def test_onerules_home_env_var_resolution(self) -> None:
        env = os.environ.copy()
        env["HOME"] = str(self.home)
        env["ONERULES_HOME"] = str(self.vault)
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{REPO_ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(REPO_ROOT)

        cp = subprocess.run(
            [sys.executable, "-m", "onerules", "init"],
            cwd=str(self.root),
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(cp.returncode, 0, msg=cp.stderr)
        self.assertTrue((self.vault / "manifest.json").is_file())

    def test_dry_run_prune_does_not_delete_or_mutate_state(self) -> None:
        init_vault(self.vault)
        ag = self.vault / "global" / "agents" / "temp.md"
        ag.write_text("---\nname: temp\ndescription: t\n---\nBody\n", encoding="utf-8")
        manifest = load_manifest(self.vault)
        apply_sync(self.vault, manifest)
        state_before = (self.vault / ".state.json").read_bytes()

        ag.unlink()
        res = apply_sync(self.vault, manifest, dry_run=True, prune=True)
        self.assertEqual(res.count("PRUNE"), 3)
        self.assertTrue((self.home / ".claude" / "agents" / "temp.md").exists())
        self.assertTrue((self.home / ".codex" / "agents" / "temp.toml").exists())
        self.assertEqual((self.vault / ".state.json").read_bytes(), state_before)


class TestReviewFixRegressions(IsolatedEnvTestCase):
    """Targeted regression tests for code-review fixes."""

    def test_executable_bit_drift_propagates_and_detects_local_perm_conflict(self) -> None:
        init_vault(self.vault)
        skill_dir = self.vault / "global" / "skills" / "exec-skill" / "scripts"
        skill_dir.mkdir(parents=True)
        src_script = skill_dir / "tool.sh"
        src_script.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        os.chmod(src_script, 0o644)

        manifest = load_manifest(self.vault)
        apply_sync(self.vault, manifest)
        dst_script = self.home / ".claude" / "skills" / "exec-skill" / "scripts" / "tool.sh"
        self.assertFalse(bool(dst_script.stat().st_mode & stat.S_IXUSR))

        # Vault chmod +x with unchanged bytes -> pending_update -> UPDATE without --force
        os.chmod(src_script, 0o755)
        report = check_status(self.vault, manifest, scope="global")
        self.assertGreaterEqual(report.scopes[0].pending_update, 3)

        res_plus = apply_sync(self.vault, manifest, scope="global")
        self.assertFalse(res_plus.has_conflicts)
        self.assertEqual(res_plus.count("UPDATE"), 3)
        self.assertTrue(bool(dst_script.stat().st_mode & stat.S_IXUSR))

        # Vault chmod -x with unchanged bytes -> UPDATE without --force
        os.chmod(src_script, 0o644)
        res_minus = apply_sync(self.vault, manifest, scope="global")
        self.assertFalse(res_minus.has_conflicts)
        self.assertEqual(res_minus.count("UPDATE"), 3)
        self.assertFalse(bool(dst_script.stat().st_mode & stat.S_IXUSR))

        # Unmanaged pre-existing target with identical bytes but differing executable bit -> CONFLICT unless --force
        codex_script = self.home / ".codex" / "skills" / "exec-skill" / "scripts" / "tool.sh"
        state_file = self.vault / ".state.json"
        state_data = json.loads(state_file.read_text(encoding="utf-8"))
        state_data.pop(str(codex_script.resolve()))
        state_file.write_text(json.dumps(state_data), encoding="utf-8")
        os.chmod(codex_script, 0o755)

        res_unmanaged_perm = apply_sync(self.vault, manifest, scope="global")
        self.assertTrue(res_unmanaged_perm.has_conflicts)
        self.assertEqual(res_unmanaged_perm.count("CONFLICT"), 1)

        res_forced = apply_sync(self.vault, manifest, scope="global", force=True)
        self.assertFalse(res_forced.has_conflicts)
        self.assertFalse(bool(codex_script.stat().st_mode & stat.S_IXUSR))

    def test_symlinked_intermediate_parent_dir_blocked_across_sync_diff_prune_and_detach(self) -> None:
        init_vault(self.vault)
        proj = self.root / "symproj"
        proj.mkdir()
        add_project(self.vault, proj, name="symproj")

        skill_src = self.vault / "projects" / "symproj" / "skills" / "myskill"
        skill_src.mkdir(parents=True)
        (skill_src / "SKILL.md").write_text("# Vault Skill\n", encoding="utf-8")

        # External directory holding sensitive file
        ext_dir = self.root / "external_dir"
        (ext_dir / "skills" / "myskill").mkdir(parents=True)
        ext_claude_file = ext_dir / "skills" / "myskill" / "SKILL.md"
        ext_claude_file.write_text("SECRET_EXTERNAL_DATA\n", encoding="utf-8")

        ext_skill_dir = self.root / "external_skill_dir"
        ext_skill_dir.mkdir()
        ext_agents_file = ext_skill_dir / "SKILL.md"
        ext_agents_file.write_text("SECRET_AGENTS_SKILL\n", encoding="utf-8")

        # 1) <project>/.claude is a symlink, and <project>/.agents/skills/myskill is a symlink
        (proj / ".claude").symlink_to(ext_dir)
        (proj / ".agents" / "skills").mkdir(parents=True)
        (proj / ".agents" / "skills" / "myskill").symlink_to(ext_skill_dir)

        manifest = load_manifest(self.vault)
        res = apply_sync(self.vault, manifest, scope="symproj")
        self.assertTrue(res.has_conflicts)
        self.assertEqual(res.count("CONFLICT"), 2)  # .claude/skills/myskill/SKILL.md and .agents/skills/myskill/SKILL.md

        # Even with --force, refuses to write through symlinked intermediate parents
        res_force = apply_sync(self.vault, manifest, scope="symproj", force=True)
        self.assertTrue(res_force.has_conflicts)
        self.assertEqual(res_force.count("CONFLICT"), 2)
        self.assertEqual(ext_claude_file.read_text(encoding="utf-8"), "SECRET_EXTERNAL_DATA\n")
        self.assertEqual(ext_agents_file.read_text(encoding="utf-8"), "SECRET_AGENTS_SKILL\n")
        self.assertFalse((ext_dir / "CLAUDE.md").exists())

        # diff reports SYMLINK_PARENT and does NOT leak external file contents
        diffs = diff_targets(self.vault, manifest, scope="symproj")
        sym_parent_diffs = [d for d in diffs if d.status == "SYMLINK_PARENT"]
        self.assertEqual(len(sym_parent_diffs), 2)
        joined_diff = "\n".join(d.diff_text for d in sym_parent_diffs)
        self.assertNotIn("SECRET_EXTERNAL_DATA", joined_diff)
        self.assertNotIn("SECRET_AGENTS_SKILL", joined_diff)

        # 2) Test --prune and detach --clean refuse to unlink through symlinked parent dir
        (proj / ".claude").unlink()
        (proj / ".agents" / "skills" / "myskill").unlink()
        apply_sync(self.vault, manifest, scope="symproj")

        # Replace real .agents/skills/myskill with symlink to ext_skill_dir (matching or different)
        import shutil

        shutil.rmtree(proj / ".agents" / "skills" / "myskill")
        (proj / ".agents" / "skills" / "myskill").symlink_to(ext_skill_dir)

        # Remove skill from vault and prune --force -> must NOT unlink ext_agents_file
        shutil.rmtree(skill_src)
        res_prune = apply_sync(self.vault, manifest, scope="symproj", prune=True, force=True)
        self.assertTrue(res_prune.has_conflicts)
        self.assertGreaterEqual(res_prune.count("PRUNE_CONFLICT"), 1)
        self.assertTrue(ext_agents_file.exists())

        # Put skill back in state by re-adding? Already still in state because PRUNE_CONFLICT kept it!
        # Detach --clean --force must ALSO skip the symlinked-parent entry and preserve ext_agents_file
        det = detach_project(self.vault, "symproj", clean=True, force=True)
        self.assertTrue(ext_agents_file.exists())
        self.assertIn(
            Path(os.path.abspath(proj / ".agents" / "skills" / "myskill" / "SKILL.md")),
            det.skipped_conflicts,
        )

    def test_project_path_overlap_rejected_in_add_adopt_and_parse_manifest(self) -> None:
        init_vault(self.vault)
        vault_sub = self.vault / "global"
        (self.vault / "AGENTS.md").write_text("# No\n", encoding="utf-8")
        (vault_sub / "CLAUDE.md").write_text("# No\n", encoding="utf-8")
        (self.home / "AGENTS.md").write_text("# Home\n", encoding="utf-8")

        for bad_path in (self.vault, vault_sub, self.home):
            with self.assertRaises(ManifestError):
                add_project(self.vault, bad_path, name="badproj")
            with self.assertRaises(ManifestError):
                adopt_project(self.vault, bad_path, name="badproj")

            raw = {
                "version": 1,
                "tools": ["claude"],
                "global": {
                    "rules": "global/AGENTS.md",
                    "skills_dir": "global/skills",
                    "agents_dir": "global/agents",
                },
                "projects": {
                    "bad": {
                        "path": str(bad_path),
                        "rules": "projects/bad/AGENTS.md",
                        "skills_dir": "projects/bad/skills",
                        "agents_dir": "projects/bad/agents",
                    }
                },
            }
            with self.assertRaises(ManifestError):
                parse_manifest(raw, self.vault)

    def test_adopt_global_include_skills_force_first_source_wins_and_no_dups(self) -> None:
        init_vault(self.vault)
        (self.home / "CLAUDE.md").write_text("# Legacy\n", encoding="utf-8")

        claude_foo = self.home / ".claude" / "skills" / "foo"
        codex_foo = self.home / ".codex" / "skills" / "foo"
        vault_foo = self.vault / "global" / "skills" / "foo"
        claude_foo.mkdir(parents=True)
        codex_foo.mkdir(parents=True)
        vault_foo.mkdir(parents=True)

        (vault_foo / "SKILL.md").write_text("old vault version\n", encoding="utf-8")
        (claude_foo / "SKILL.md").write_text("claude wins version\n", encoding="utf-8")
        (codex_foo / "SKILL.md").write_text("codex loses version\n", encoding="utf-8")

        res = adopt_global(self.vault, include_skills=True, force=True)
        self.assertEqual(res.imported_skills, ["foo"])
        self.assertEqual((vault_foo / "SKILL.md").read_text(encoding="utf-8"), "claude wins version\n")
        self.assertTrue(
            any("foo" in w and "codex" in w and "earlier tool" in w for w in res.warnings),
            msg=res.warnings,
        )

    def test_codex_nested_git_chain_size_warning(self) -> None:
        init_vault(self.vault)
        root_proj = self.root / "monorepo"
        child_proj = root_proj / "services" / "api"
        child_proj.mkdir(parents=True)
        (root_proj / ".git").mkdir()

        add_project(self.vault, root_proj, name="root")
        add_project(self.vault, child_proj, name="child")

        # 10,000 + 15,000 + 10,000 = 35,000 > 32,768, while global + child = 20,000 <= 32,768
        (self.vault / "global" / "AGENTS.md").write_bytes(b"g" * 10_000)
        (self.vault / "projects" / "root" / "AGENTS.md").write_bytes(b"r" * 15_000)
        (self.vault / "projects" / "child" / "AGENTS.md").write_bytes(b"c" * 10_000)

        report = check_status(self.vault, load_manifest(self.vault), scope="child")
        self.assertTrue(
            any(
                "35000 bytes" in w and "Codex project_doc_max_bytes" in w and "root" in w
                for w in report.warnings
            ),
            msg=report.warnings,
        )
        self.assertFalse(any("Antigravity limit" in w for w in report.warnings))

    def test_agents_codec_yaml_edge_cases_and_tomllib_none_fallback(self) -> None:
        # 1. Zero-indented list before codex block
        md_zero_list = (
            "---\n"
            "name: list-agent\n"
            "description: Handles lists\n"
            "tools:\n"
            "- Read\n"
            "- Grep\n"
            "codex:\n"
            "  model: gpt-5\n"
            "---\n"
            "Instructions.\n"
        )
        spec_list = parse_agent_markdown(md_zero_list, fallback_name="fallback")
        self.assertEqual(spec_list.model, "gpt-5")
        self.assertEqual(spec_list.developer_instructions, "Instructions.\n")

        # 2. Indented --- inside description: | must not close frontmatter early
        md_indented_dash = (
            "---\n"
            "name: dash-agent\n"
            "description: |\n"
            "  line1\n"
            "  ---\n"
            "  line2\n"
            "codex:\n"
            "  model: gpt-5-codex\n"
            "---\n"
            "Body.\n"
        )
        spec_dash = parse_agent_markdown(md_indented_dash, fallback_name="fallback")
        self.assertEqual(spec_dash.description, "line1\n---\nline2\n")
        self.assertEqual(spec_dash.model, "gpt-5-codex")
        self.assertEqual(spec_dash.developer_instructions, "Body.\n")

        # 3. Unclosed frontmatter raises AgentCodecError
        with self.assertRaises(AgentCodecError):
            parse_agent_markdown("---\nname: broken\ndescription: oops\n", fallback_name="broken")

        # 4. Quoted commas in flow list
        parsed_map, _ = _parse_yaml_mapping(['tools: ["a, b", \'c, d\', plain]'])
        self.assertEqual(parsed_map["tools"], ["a, b", "c, d", "plain"])

        # 5. tomllib=None fallback (Python 3.10 simulation) still compiles valid TOML
        with mock.patch.object(agents_codec, "tomllib", None):
            toml_text = compile_agent_toml(spec_dash, "global/agents/dash-agent.md")
        self.assertIn('name = "dash-agent"', toml_text)
        self.assertIn('model = "gpt-5-codex"', toml_text)
        if tomllib is not None:
            parsed = tomllib.loads(toml_text)
            self.assertEqual(parsed["name"], "dash-agent")
            self.assertEqual(parsed["description"], "line1\n---\nline2\n")
            self.assertEqual(parsed["model"], "gpt-5-codex")

    def test_vault_symlink_escape_and_corrupt_state_rejected_cleanly(self) -> None:
        init_vault(self.vault)
        outside = self.root / "outside_secret.md"
        outside.write_text("OUTSIDE SECRET\n", encoding="utf-8")

        skill_dir = self.vault / "global" / "skills" / "bad-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("ok\n", encoding="utf-8")
        (skill_dir / "escape.md").symlink_to(outside)

        with self.assertRaises(SyncError):
            build_sync_plan(self.vault, load_manifest(self.vault))

        cp_sync = self.run_cli("--vault", str(self.vault), "sync")
        self.assertEqual(cp_sync.returncode, 1)
        self.assertIn("Error:", cp_sync.stderr)
        self.assertNotIn("Traceback", cp_sync.stderr)

        # Clean up escaping symlink, then test corrupt .state.json errors
        (skill_dir / "escape.md").unlink()
        state_path = self.vault / ".state.json"

        # Relative key path
        state_path.write_text(
            json.dumps(
                {
                    "relative/path.md": {
                        "sha256": "abc",
                        "source": "global/AGENTS.md",
                        "kind": "rules",
                        "scope": "global",
                        "tools": ["claude"],
                    }
                }
            ),
            encoding="utf-8",
        )
        with self.assertRaises(StateError):
            load_state(self.vault)
        cp_rel = self.run_cli("--vault", str(self.vault), "status")
        self.assertEqual(cp_rel.returncode, 1)
        self.assertIn("Error:", cp_rel.stderr)
        self.assertNotIn("Traceback", cp_rel.stderr)

        # Non-list tools field
        state_path.write_text(
            json.dumps(
                {
                    str((self.home / ".claude" / "CLAUDE.md").resolve()): {
                        "sha256": "abc",
                        "source": "global/AGENTS.md",
                        "kind": "rules",
                        "scope": "global",
                        "tools": "claude",
                    }
                }
            ),
            encoding="utf-8",
        )
        with self.assertRaises(StateError):
            load_state(self.vault)
        cp_tools = self.run_cli("--vault", str(self.vault), "sync")
        self.assertEqual(cp_tools.returncode, 1)
        self.assertIn("Error:", cp_tools.stderr)
        self.assertNotIn("Traceback", cp_tools.stderr)

    def test_empty_vault_flag_disabled_tool_warnings_and_binary_diff(self) -> None:
        # 1. Empty --vault "" rejected cleanly
        with self.assertRaises(ValueError):
            resolve_vault_dir("")
        cp_empty = self.run_cli("--vault", "", "status")
        self.assertEqual(cp_empty.returncode, 1)
        self.assertIn("Error:", cp_empty.stderr)
        self.assertNotIn("Traceback", cp_empty.stderr)

        # 2. Disabled tool warnings suppressed
        init_vault(self.vault)
        proj = self.root / "claude_only"
        proj.mkdir()
        add_project(self.vault, proj, name="claude_only")
        (self.vault / "global" / "AGENTS.md").write_bytes(b"x" * 40_000)
        (self.home / "CLAUDE.md").write_text("# Legacy\n", encoding="utf-8")

        manifest = load_manifest(self.vault)
        manifest.tools = ["claude"]
        save_manifest(self.vault, manifest)
        report_claude_only = check_status(self.vault, load_manifest(self.vault))
        self.assertFalse(any("Antigravity limit" in w for w in report_claude_only.warnings))
        self.assertFalse(any("Codex project_doc_max_bytes" in w for w in report_claude_only.warnings))
        self.assertTrue(any("Legacy" in w for w in report_claude_only.warnings))

        manifest.tools = ["codex"]
        save_manifest(self.vault, manifest)
        report_codex_only = check_status(self.vault, load_manifest(self.vault))
        self.assertFalse(any("Legacy" in w for w in report_codex_only.warnings))
        self.assertFalse(any("Antigravity limit" in w for w in report_codex_only.warnings))
        self.assertTrue(any("Codex project_doc_max_bytes" in w for w in report_codex_only.warnings))

        # 3. Binary file diff
        manifest.tools = ["claude"]
        save_manifest(self.vault, manifest)
        (self.vault / "global" / "AGENTS.md").write_text("# Normal\n", encoding="utf-8")
        bin_skill = self.vault / "global" / "skills" / "bin-skill"
        bin_skill.mkdir(parents=True)
        (bin_skill / "SKILL.md").write_text("# Bin\n", encoding="utf-8")
        (bin_skill / "icon.bin").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x01\xff")

        apply_sync(self.vault, load_manifest(self.vault), scope="global")
        dst_bin = self.home / ".claude" / "skills" / "bin-skill" / "icon.bin"
        dst_bin.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x02\xfe")

        diffs = diff_targets(self.vault, load_manifest(self.vault), scope="global")
        bin_diffs = [d for d in diffs if d.dst.name == "icon.bin"]
        self.assertEqual(len(bin_diffs), 1)
        self.assertIn("Binary files", bin_diffs[0].diff_text)
        self.assertIn("differ", bin_diffs[0].diff_text)

    def test_adopt_skips_non_skill_dirs_without_skill_md_with_warning(self) -> None:
        init_vault(self.vault)
        (self.home / "CLAUDE.md").write_text("# Legacy Global\n", encoding="utf-8")

        # Global: valid skill + non-skill dir without SKILL.md (e.g. ~/.claude/skills/synced/)
        g_valid = self.home / ".claude" / "skills" / "valid-skill"
        g_valid.mkdir(parents=True)
        (g_valid / "SKILL.md").write_text("# Valid\n", encoding="utf-8")

        g_nonskill = self.home / ".claude" / "skills" / "synced"
        g_nonskill.mkdir(parents=True)
        (g_nonskill / "internal.json").write_text('{"state": 1}\n', encoding="utf-8")

        res_global = adopt_global(self.vault, include_skills=True, force=True)
        self.assertEqual(res_global.imported_skills, ["valid-skill"])
        self.assertTrue((self.vault / "global" / "skills" / "valid-skill" / "SKILL.md").is_file())
        self.assertFalse((self.vault / "global" / "skills" / "synced").exists())
        self.assertTrue(
            any("Skipping non-skill directory without SKILL.md" in w and "synced" in w for w in res_global.warnings),
            msg=res_global.warnings,
        )

        # Project: valid skill + non-skill dir without SKILL.md
        proj = self.root / "proj_skills"
        proj.mkdir()
        (proj / "AGENTS.md").write_text("# Proj\n", encoding="utf-8")
        p_valid = proj / ".claude" / "skills" / "proj-valid"
        p_valid.mkdir(parents=True)
        (p_valid / "SKILL.md").write_text("# Proj Valid\n", encoding="utf-8")
        p_nonskill = proj / ".agents" / "skills" / "synced"
        p_nonskill.mkdir(parents=True)
        (p_nonskill / "cache.dat").write_text("internal\n", encoding="utf-8")

        res_proj = adopt_project(self.vault, proj, name="proj_skills", include_skills=True)
        self.assertEqual(res_proj.imported_skills, ["proj-valid"])
        self.assertTrue((self.vault / "projects" / "proj_skills" / "skills" / "proj-valid" / "SKILL.md").is_file())
        self.assertFalse((self.vault / "projects" / "proj_skills" / "skills" / "synced").exists())
        self.assertTrue(
            any("Skipping non-skill directory without SKILL.md" in w and "synced" in w for w in res_proj.warnings),
            msg=res_proj.warnings,
        )


class TestV020LibraryMountAndCatalog(IsolatedEnvTestCase):
    """Comprehensive tests for v0.2.0 unified library, declarative mounts, aliases, and SKILLS.md catalog."""

    def _create_library_skill(
        self,
        name: str,
        skill_md: str,
        extra_files: dict[str, tuple[bytes, bool]] | None = None,
    ) -> Path:
        skill_dir = self.vault / "skills" / name
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text(skill_md, encoding="utf-8")
        if extra_files:
            for rel, (data, exe) in extra_files.items():
                dst = skill_dir / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(data)
                os.chmod(dst, 0o755 if exe else 0o644)
        return skill_dir

    def _create_library_agent(self, name: str, agent_md: str) -> Path:
        agent_path = self.vault / "agents" / f"{name}.md"
        agent_path.parent.mkdir(parents=True, exist_ok=True)
        agent_path.write_text(agent_md, encoding="utf-8")
        return agent_path

    def test_init_creates_library_dirs_and_v01_backward_compat_and_nullable_dirs(self) -> None:
        init_vault(self.vault)
        self.assertTrue((self.vault / "skills").is_dir())
        self.assertTrue((self.vault / "agents").is_dir())
        manifest = load_manifest(self.vault)
        self.assertEqual(manifest.skills_library, "skills")
        self.assertEqual(manifest.agents_library, "agents")

        # v0.1.0 manifest without skills_library / agents_library / skills / agents loads & syncs cleanly
        proj = self.root / "v01proj"
        proj.mkdir()
        (self.vault / "projects" / "v01proj").mkdir(parents=True)
        (self.vault / "projects" / "v01proj" / "AGENTS.md").write_text("# v0.1\n", encoding="utf-8")
        v01_raw = {
            "version": 1,
            "tools": ["claude", "codex", "antigravity"],
            "global": {
                "rules": "global/AGENTS.md",
                "skills_dir": "global/skills",
                "agents_dir": "global/agents",
            },
            "projects": {
                "v01proj": {
                    "path": str(proj),
                    "rules": "projects/v01proj/AGENTS.md",
                    "skills_dir": "projects/v01proj/skills",
                    "agents_dir": "projects/v01proj/agents",
                }
            },
        }
        (self.vault / "manifest.json").write_text(json.dumps(v01_raw), encoding="utf-8")
        loaded_v01 = load_manifest(self.vault)
        self.assertEqual(loaded_v01.skills_library, "skills")
        self.assertEqual(loaded_v01.global_config.skills, [])
        res_v01 = apply_sync(self.vault, loaded_v01)
        self.assertFalse(res_v01.has_conflicts)
        self.assertEqual((proj / "CLAUDE.md").read_text(encoding="utf-8"), "# v0.1\n")

        # Manifest with optional rules: None, skills_dir: None, agents_dir: None + mount lists
        self._create_library_skill("lib-skill", "---\nname: lib-skill\ndescription: Lib skill\n---\nBody\n")
        self._create_library_agent("lib-agent", "---\nname: lib-agent\ndescription: Lib agent\n---\nAct.\n")
        nullable_raw = {
            "version": 1,
            "tools": ["claude", "codex", "antigravity"],
            "skills_library": "skills",
            "agents_library": "agents",
            "global": {
                "rules": None,
                "skills_dir": None,
                "agents_dir": None,
                "skills": ["lib-skill"],
                "agents": [{"source": "lib-agent", "as": "helper"}],
            },
            "projects": {
                "v01proj": {
                    "path": str(proj),
                    "rules": None,
                    "skills_dir": None,
                    "agents_dir": None,
                    "skills": [{"source": "lib-skill", "as": "proj-lib"}],
                }
            },
        }
        parsed = parse_manifest(nullable_raw, self.vault)
        self.assertIsNone(parsed.global_config.rules)
        self.assertIsNone(parsed.projects["v01proj"].rules)
        save_manifest(self.vault, parsed)

        res_null = apply_sync(self.vault, load_manifest(self.vault), prune=True)
        self.assertFalse(res_null.has_conflicts)
        self.assertEqual(res_null.warnings, [])
        self.assertTrue((self.home / ".claude" / "skills" / "lib-skill" / "SKILL.md").is_file())
        self.assertTrue((self.home / ".claude" / "agents" / "helper.md").is_file())
        self.assertTrue((proj / ".agents" / "skills" / "proj-lib" / "SKILL.md").is_file())
        report = check_status(self.vault, load_manifest(self.vault))
        self.assertEqual(report.warnings, [])

    def test_manifest_and_sync_validation_for_mounts_and_collisions(self) -> None:
        init_vault(self.vault)
        proj = self.root / "valproj"
        proj.mkdir()
        add_project(self.vault, proj, name="valproj")

        # Invalid asset names
        for bad_name in ("../escape", "a/b", ".hidden", "", "bad name"):
            with self.assertRaises(ManifestError):
                validate_asset_name(bad_name)

        base = {
            "version": 1,
            "tools": ["claude"],
            "skills_library": "skills",
            "agents_library": "agents",
            "global": {
                "rules": "global/AGENTS.md",
                "skills_dir": "global/skills",
                "agents_dir": "global/agents",
            },
            "projects": {},
        }

        # Invalid mount name in manifest
        bad_name_raw = json.loads(json.dumps(base))
        bad_name_raw["global"]["skills"] = ["../escape"]
        with self.assertRaises(ManifestError):
            parse_manifest(bad_name_raw, self.vault)

        # Unknown key in mount dict
        bad_key_raw = json.loads(json.dumps(base))
        bad_key_raw["global"]["skills"] = [{"source": "foo", "as": "bar", "extra": 1}]
        with self.assertRaises(ManifestError):
            parse_manifest(bad_key_raw, self.vault)

        # Missing 'as' in mount dict
        missing_as_raw = json.loads(json.dumps(base))
        missing_as_raw["global"]["agents"] = [{"source": "foo"}]
        with self.assertRaises(ManifestError):
            parse_manifest(missing_as_raw, self.vault)

        # Duplicate target_name in same scope
        dup_target_raw = json.loads(json.dumps(base))
        dup_target_raw["global"]["skills"] = [
            "progress",
            {"source": "steward-progress", "as": "progress"},
        ]
        with self.assertRaises(ManifestError):
            parse_manifest(dup_target_raw, self.vault)

        # Missing mounted library source on sync
        missing_lib_raw = json.loads(json.dumps(base))
        missing_lib_raw["global"]["skills"] = ["does-not-exist"]
        m_missing = parse_manifest(missing_lib_raw, self.vault)
        with self.assertRaises(SyncError):
            build_sync_plan(self.vault, m_missing)
        save_manifest(self.vault, m_missing)
        cp_missing = self.run_cli("--vault", str(self.vault), "sync", "--scope", "global")
        self.assertEqual(cp_missing.returncode, 1)
        self.assertIn("Error:", cp_missing.stderr)

        # Collision between mounted library skill and scope-local skills_dir skill with same target_name
        self._create_library_skill("steward-progress", "---\nname: steward-progress\n---\nLib\n")
        local_colliding = self.vault / "global" / "skills" / "progress"
        local_colliding.mkdir(parents=True)
        (local_colliding / "SKILL.md").write_text("---\nname: progress\n---\nLocal\n", encoding="utf-8")

        collision_raw = json.loads(json.dumps(base))
        collision_raw["global"]["skills"] = [{"source": "steward-progress", "as": "progress"}]
        m_collision = parse_manifest(collision_raw, self.vault)
        with self.assertRaises(SyncError):
            build_sync_plan(self.vault, m_collision)

    def test_alias_frontmatter_rewriting_and_strict_one_way_invariant(self) -> None:
        init_vault(self.vault)
        proj = self.root / "aliasproj"
        proj.mkdir()
        add_project(self.vault, proj, name="aliasproj")

        skill_md = (
            "---\n"
            "name: steward-progress\n"
            "description: Track steward progress\n"
            "---\n"
            "# Steward Progress\n"
            "Run scripts/check.sh.\n"
        )
        skill_dir = self._create_library_skill(
            "steward-progress",
            skill_md,
            extra_files={"scripts/check.sh": (b"#!/bin/sh\necho ok\n", True)},
        )

        non_aliased_md = "---\nname:   exact-skill  \ndescription: Exact bytes\n---\nBody.\n"
        self._create_library_skill("exact-skill", non_aliased_md)

        agent_md = (
            "---\n"
            "name: code-auditor\n"
            "description: Audits code carefully\n"
            "model: claude-opus-4\n"
            "codex:\n"
            "  model: gpt-5.3-codex\n"
            "---\n"
            "Audit every diff.\n"
        )
        agent_src = self._create_library_agent("code-auditor", agent_md)

        vault_skills_snap = _snapshot_tree(self.vault / "skills")
        vault_agents_snap = _snapshot_tree(self.vault / "agents")

        manifest = load_manifest(self.vault)
        manifest.projects["aliasproj"].skills = [
            AssetMount(source="steward-progress", target_name="progress"),
            AssetMount(source="exact-skill", target_name="exact-skill"),
        ]
        manifest.projects["aliasproj"].agents = [
            AssetMount(source="code-auditor", target_name="auditor"),
        ]
        save_manifest(self.vault, manifest)

        res = apply_sync(self.vault, load_manifest(self.vault), scope="aliasproj")
        self.assertFalse(res.has_conflicts)

        # Skill alias targets rewritten in memory to name: progress, supporting file copied verbatim with +x
        for skill_target in (
            proj / ".claude" / "skills" / "progress",
            proj / ".agents" / "skills" / "progress",
        ):
            written_md = (skill_target / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn("name: progress\n", written_md)
            self.assertIn("description: Track steward progress\n", written_md)
            self.assertNotIn("name: steward-progress", written_md)
            script = skill_target / "scripts" / "check.sh"
            self.assertEqual(script.read_bytes(), b"#!/bin/sh\necho ok\n")
            self.assertTrue(bool(script.stat().st_mode & stat.S_IXUSR))

        # Non-aliased mount copies bytes verbatim
        self.assertEqual(
            (proj / ".claude" / "skills" / "exact-skill" / "SKILL.md").read_text(encoding="utf-8"),
            non_aliased_md,
        )

        # Agent alias targets: Claude/Antigravity .md has name: auditor; Codex .toml has name = "auditor"
        for md_dst in (
            proj / ".claude" / "agents" / "auditor.md",
            proj / ".agents" / "agents" / "auditor.md",
        ):
            txt = md_dst.read_text(encoding="utf-8")
            self.assertIn("name: auditor\n", txt)
            self.assertIn("description: Audits code carefully\n", txt)
            self.assertNotIn("name: code-auditor", txt)

        toml_dst = proj / ".codex" / "agents" / "auditor.toml"
        toml_text = toml_dst.read_text(encoding="utf-8")
        self.assertIn('name = "auditor"', toml_text)
        self.assertIn('model = "gpt-5.3-codex"', toml_text)
        self.assertNotIn("claude-opus-4", toml_text)
        if tomllib is not None:
            parsed_toml = tomllib.loads(toml_text)
            self.assertEqual(parsed_toml["name"], "auditor")
            self.assertEqual(parsed_toml["model"], "gpt-5.3-codex")
            self.assertEqual(parsed_toml["developer_instructions"], "Audit every diff.\n")

        # Strict one-way invariant: vault library files 100% untouched
        self.assertEqual(_snapshot_tree(self.vault / "skills"), vault_skills_snap)
        self.assertEqual(_snapshot_tree(self.vault / "agents"), vault_agents_snap)
        self.assertIn("name: steward-progress\n", (skill_dir / "SKILL.md").read_text(encoding="utf-8"))
        self.assertIn("name: code-auditor\n", agent_src.read_text(encoding="utf-8"))

        # rewrite_frontmatter_name inserts name if missing from frontmatter
        no_name_fm = "---\ndescription: Missing name field\n---\nBody\n"
        inserted = rewrite_frontmatter_name(no_name_fm, "inserted-name")
        self.assertIn("name: inserted-name\ndescription: Missing name field\n", inserted)

    def test_mount_unmount_cli_and_prune_and_adopt_to_library(self) -> None:
        init_vault(self.vault)
        proj = self.root / "cli_proj"
        proj.mkdir()
        add_project(self.vault, proj, name="cli_proj")

        self._create_library_skill("steward-progress", "---\nname: steward-progress\ndescription: Steward\n---\nBody\n")
        self._create_library_agent("code-auditor", "---\nname: code-auditor\ndescription: Auditor\n---\nCheck.\n")

        # Mount skill with --as and agent with --kind agent --as via CLI
        cp_m1 = self.run_cli(
            "--vault", str(self.vault), "mount", "cli_proj", "steward-progress", "--as", "progress"
        )
        self.assertEqual(cp_m1.returncode, 0, msg=cp_m1.stderr)
        cp_m2 = self.run_cli(
            "--vault", str(self.vault), "mount", "cli_proj", "code-auditor", "--kind", "agent", "--as", "auditor"
        )
        self.assertEqual(cp_m2.returncode, 0, msg=cp_m2.stderr)

        m = load_manifest(self.vault)
        self.assertEqual(m.projects["cli_proj"].skills, [AssetMount("steward-progress", "progress")])
        self.assertEqual(m.projects["cli_proj"].agents, [AssetMount("code-auditor", "auditor")])

        cp_sync1 = self.run_cli("--vault", str(self.vault), "sync", "--scope", "cli_proj")
        self.assertEqual(cp_sync1.returncode, 0, msg=cp_sync1.stderr)
        self.assertTrue((proj / ".claude" / "skills" / "progress" / "SKILL.md").is_file())
        self.assertTrue((proj / ".codex" / "agents" / "auditor.toml").is_file())

        # Locally edit one target copy before unmounting to verify --prune protection
        edited_claude_skill = proj / ".claude" / "skills" / "progress" / "SKILL.md"
        edited_claude_skill.write_text("LOCAL EDIT\n", encoding="utf-8")

        cp_u1 = self.run_cli("--vault", str(self.vault), "unmount", "cli_proj", "progress")
        self.assertEqual(cp_u1.returncode, 0, msg=cp_u1.stderr)
        cp_u2 = self.run_cli("--vault", str(self.vault), "unmount", "cli_proj", "auditor", "--kind", "agent")
        self.assertEqual(cp_u2.returncode, 0, msg=cp_u2.stderr)

        cp_prune = self.run_cli("--vault", str(self.vault), "sync", "--prune", "--scope", "cli_proj")
        self.assertEqual(cp_prune.returncode, 2)  # edited_claude_skill -> PRUNE_CONFLICT
        self.assertTrue(edited_claude_skill.is_file())
        self.assertFalse((proj / ".agents" / "skills" / "progress").exists())
        self.assertFalse((proj / ".codex" / "agents" / "auditor.toml").exists())

        # Now adopt-global --include-skills --library and adopt --include-skills --library deduplicate identical skills
        identical_skill_md = "---\nname: shared-tool\ndescription: Shared tool\n---\nSame bytes.\n"
        g_skill = self.home / ".claude" / "skills" / "shared-tool"
        g_skill.mkdir(parents=True)
        (g_skill / "SKILL.md").write_text(identical_skill_md, encoding="utf-8")
        (self.home / "CLAUDE.md").write_text("# Global\n", encoding="utf-8")

        cp_ag = self.run_cli(
            "--vault", str(self.vault), "adopt-global", "--include-skills", "--library", "--force"
        )
        self.assertEqual(cp_ag.returncode, 0, msg=cp_ag.stderr)
        self.assertTrue((self.vault / "skills" / "shared-tool" / "SKILL.md").is_file())
        self.assertEqual(
            load_manifest(self.vault).global_config.skills,
            [AssetMount("shared-tool", "shared-tool")],
        )

        # Adopt second project with identical skill -> deduplicated into vault/skills/shared-tool & mounted
        proj2 = self.root / "proj2"
        (proj2 / ".agents" / "skills" / "shared-tool").mkdir(parents=True)
        (proj2 / ".agents" / "skills" / "shared-tool" / "SKILL.md").write_text(
            identical_skill_md, encoding="utf-8"
        )
        (proj2 / "AGENTS.md").write_text("# Proj2\n", encoding="utf-8")

        cp_ap = self.run_cli(
            "--vault", str(self.vault), "adopt", str(proj2), "--name", "proj2", "--include-skills", "--library"
        )
        self.assertEqual(cp_ap.returncode, 0, msg=cp_ap.stderr)
        self.assertEqual(
            load_manifest(self.vault).projects["proj2"].skills,
            [AssetMount("shared-tool", "shared-tool")],
        )

    def test_visual_catalog_generation_auto_refresh_and_readonly_invariants(self) -> None:
        init_vault(self.vault)
        proj_a = self.root / "alpha"
        proj_b = self.root / "beta"
        proj_a.mkdir()
        proj_b.mkdir()
        add_project(self.vault, proj_a, name="alpha")
        add_project(self.vault, proj_b, name="beta")

        # Library skills: global-mounted, aliased in alpha, two standby skills
        self._create_library_skill(
            "common-lint",
            "---\nname: common-lint\ndescription: Lints code | checks style\n---\nBody\n",
        )
        self._create_library_skill(
            "steward-progress",
            "---\nname: steward-progress\ndescription: Steward workflow tracker\n---\nBody\n",
        )
        self._create_library_skill(
            "project-progress",
            "---\nname: project-progress\ndescription: Standby project progress tracker\n---\nBody\n",
        )
        # Scope-local skill in beta
        local_beta = self.vault / "projects" / "beta" / "skills" / "beta-only"
        local_beta.mkdir(parents=True)
        (local_beta / "SKILL.md").write_text(
            "---\nname: beta-only\ndescription: Local to beta\n---\nBody\n", encoding="utf-8"
        )

        mount_asset(self.vault, "global", "common-lint")
        mount_asset(self.vault, "alpha", "steward-progress", alias="progress")

        catalog_path = self.vault / "SKILLS.md"
        self.assertFalse(catalog_path.exists())

        # status and diff NEVER write SKILLS.md
        self.assertEqual(self.run_cli("--vault", str(self.vault), "status").returncode, 0)
        self.assertEqual(self.run_cli("--vault", str(self.vault), "diff").returncode, 0)
        self.assertFalse(catalog_path.exists())

        # sync --dry-run and sync --no-catalog NEVER write SKILLS.md
        self.assertEqual(self.run_cli("--vault", str(self.vault), "sync", "--dry-run").returncode, 0)
        self.assertFalse(catalog_path.exists())
        self.assertEqual(self.run_cli("--vault", str(self.vault), "sync", "--no-catalog").returncode, 0)
        self.assertFalse(catalog_path.exists())

        # Normal sync automatically writes vault/SKILLS.md
        self.assertEqual(self.run_cli("--vault", str(self.vault), "sync").returncode, 0)
        self.assertTrue(catalog_path.is_file())
        content = catalog_path.read_text(encoding="utf-8")

        # Check matrix symbols, escaped pipe in description, local marker, assembly list, and standby section
        self.assertIn("Lints code \\| checks style", content)
        self.assertIn("| `common-lint` | Lints code \\| checks style | ✅ | — | — |", content)
        self.assertIn("| `steward-progress` | Steward workflow tracker | — | ✅ (`-> progress`) | — |", content)
        self.assertIn("| `beta-only` | Local to beta | — | — | 🔹 (local) |", content)
        self.assertIn("- `steward-progress` -> `progress`", content)
        self.assertIn("- `beta-only` *(local)*", content)
        self.assertIn("## 未装配（备用）Skills", content)
        self.assertIn("- `project-progress`：Standby project progress tracker", content)

        # Unmount steward-progress -> both steward-progress and project-progress appear in standby after catalog cmd
        unmount_asset(self.vault, "alpha", "progress")
        custom_out = self.root / "custom_skills.md"
        cp_cat_custom = self.run_cli(
            "--vault", str(self.vault), "catalog", "--output", str(custom_out)
        )
        self.assertEqual(cp_cat_custom.returncode, 0, msg=cp_cat_custom.stderr)
        custom_text = custom_out.read_text(encoding="utf-8")
        self.assertIn("- `steward-progress`：Steward workflow tracker", custom_text)
        self.assertIn("- `project-progress`：Standby project progress tracker", custom_text)

        # status and diff still never overwrite SKILLS.md after it exists
        catalog_path.write_text("SENTINEL\n", encoding="utf-8")
        self.assertEqual(self.run_cli("--vault", str(self.vault), "status").returncode, 0)
        self.assertEqual(self.run_cli("--vault", str(self.vault), "diff").returncode, 0)
        self.assertEqual(catalog_path.read_text(encoding="utf-8"), "SENTINEL\n")

        # onerules catalog refreshes vault/SKILLS.md directly
        self.assertEqual(self.run_cli("--vault", str(self.vault), "catalog").returncode, 0)
        self.assertIn("# Skills 装配总览（onerules）", catalog_path.read_text(encoding="utf-8"))

    def test_catalog_skips_escaping_symlinks_and_rejects_invalid_output_paths(self) -> None:
        init_vault(self.vault)

        outside_dir = self.root / "outside_skill"
        outside_dir.mkdir()
        (outside_dir / "SKILL.md").write_text(
            "---\nname: outside\ndescription: LEAKED_DIR_SECRET\n---\nBody\n",
            encoding="utf-8",
        )
        outside_md = self.root / "outside_secret.md"
        outside_md.write_text(
            "---\nname: secret\ndescription: LEAKED_FILE_SECRET\n---\nBody\n",
            encoding="utf-8",
        )

        # 1) Symlinked skill dir pointing outside vault
        (self.vault / "skills" / "escape-dir").symlink_to(outside_dir)

        # 2) Real skill dir with symlinked SKILL.md pointing outside vault
        escape_file_skill = self.vault / "skills" / "escape-file"
        escape_file_skill.mkdir()
        (escape_file_skill / "SKILL.md").symlink_to(outside_md)

        # 3) Local symlinked skill dir pointing outside vault
        (self.vault / "global" / "skills" / "local-escape").symlink_to(outside_dir)

        # Even if escape-file is mounted, catalog must never read outside_md
        manifest = load_manifest(self.vault)
        manifest.global_config.skills = [AssetMount("escape-file", "escape-file")]
        save_manifest(self.vault, manifest)

        rendered = render_skills_catalog(self.vault, load_manifest(self.vault))
        self.assertNotIn("LEAKED_DIR_SECRET", rendered)
        self.assertNotIn("LEAKED_FILE_SECRET", rendered)
        self.assertNotIn("escape-dir", rendered)
        self.assertNotIn("local-escape", rendered)

        # Invalid catalog --output "" and --output <existing_dir> fail cleanly with exit 1 and no stray temp files
        cp_empty = self.run_cli("--vault", str(self.vault), "catalog", "--output", "")
        self.assertEqual(cp_empty.returncode, 1)
        self.assertIn("Error:", cp_empty.stderr)
        self.assertNotIn("Traceback", cp_empty.stderr)

        out_dir = self.root / "existing_dir"
        out_dir.mkdir()
        cp_dir = self.run_cli("--vault", str(self.vault), "catalog", "--output", str(out_dir))
        self.assertEqual(cp_dir.returncode, 1)
        self.assertIn("Error:", cp_dir.stderr)
        self.assertNotIn("Traceback", cp_dir.stderr)
        self.assertEqual(list(out_dir.iterdir()), [])
        self.assertEqual([p for p in self.root.iterdir() if p.name.startswith(".")], [])

    def test_rewrite_frontmatter_name_quoted_keys_and_block_scalar_with_comment(self) -> None:
        double_quoted = '---\n"name": old-name\ndescription: Keep me\n---\nBody\n'
        res_dq = rewrite_frontmatter_name(double_quoted, "new-name")
        self.assertEqual(res_dq.count("name:"), 1)
        self.assertIn("name: new-name\n", res_dq)
        self.assertNotIn("old-name", res_dq)

        single_quoted = "---\n'name': old-name\ndescription: Keep me\n---\nBody\n"
        res_sq = rewrite_frontmatter_name(single_quoted, "new-name")
        self.assertEqual(res_sq.count("name:"), 1)
        self.assertIn("name: new-name\n", res_sq)
        self.assertNotIn("old-name", res_sq)

        multiline_comment = (
            "---\n"
            "name: | # inline comment\n"
            "  old-line-1\n"
            "  old-line-2\n"
            "description: Keep me\n"
            "---\n"
            "Body\n"
        )
        res_ml = rewrite_frontmatter_name(multiline_comment, "new-name")
        self.assertEqual(
            res_ml,
            "---\nname: new-name\ndescription: Keep me\n---\nBody\n",
        )

    def test_adopt_global_library_skips_broken_nonskill_and_invalid_asset_names(self) -> None:
        init_vault(self.vault)
        (self.home / "CLAUDE.md").write_text("# Legacy\n", encoding="utf-8")

        skills_root = self.home / ".claude" / "skills"
        skills_root.mkdir(parents=True)

        # 1) Non-skill directory lacking SKILL.md that also contains a broken symlink
        nonskill_dir = skills_root / "synced"
        nonskill_dir.mkdir()
        (nonskill_dir / "broken_link").symlink_to(self.root / "nonexistent_target")

        # 2) Directory with invalid asset name (contains space) even though it has SKILL.md
        bad_name_dir = skills_root / "bad skill"
        bad_name_dir.mkdir()
        (bad_name_dir / "SKILL.md").write_text("---\nname: bad skill\n---\nBody\n", encoding="utf-8")

        # 3) Valid skill directory
        good_dir = skills_root / "good-skill"
        good_dir.mkdir()
        (good_dir / "SKILL.md").write_text("---\nname: good-skill\n---\nBody\n", encoding="utf-8")

        res = adopt_global(
            self.vault,
            include_skills=True,
            force=True,
            to_library=True,
        )
        self.assertEqual(res.imported_skills, ["good-skill"])
        self.assertTrue((self.vault / "skills" / "good-skill" / "SKILL.md").is_file())
        self.assertFalse((self.vault / "skills" / "synced").exists())
        self.assertFalse((self.vault / "skills" / "bad skill").exists())
        self.assertEqual(
            load_manifest(self.vault).global_config.skills,
            [AssetMount("good-skill", "good-skill")],
        )
        self.assertTrue(
            any("Skipping non-skill directory without SKILL.md" in w and "synced" in w for w in res.warnings),
            msg=res.warnings,
        )
        self.assertTrue(
            any("bad skill" in w and "Invalid" in w for w in res.warnings),
            msg=res.warnings,
        )

    def test_catalog_html_and_both_formats_offline_and_error_handling(self) -> None:
        init_vault(self.vault)
        proj = self.root / "dash_proj"
        proj.mkdir()
        add_project(self.vault, proj, name="dash_proj")

        self._create_library_skill(
            "lib-sk",
            "---\nname: lib-sk\ndescription: Library skill\n---\nBody\n",
        )
        mount_asset(self.vault, "dash_proj", "lib-sk", alias="sk-alias")

        # 1) --format html writes vault/DASHBOARD.html
        cp_html = self.run_cli("--vault", str(self.vault), "catalog", "--format", "html")
        self.assertEqual(cp_html.returncode, 0, msg=cp_html.stderr)
        dash_path = self.vault / "DASHBOARD.html"
        self.assertTrue(dash_path.is_file())
        self.assertFalse((self.vault / "SKILLS.md").exists())

        html_text = dash_path.read_text(encoding="utf-8")
        self.assertTrue(html_text.lstrip().lower().startswith("<!doctype html>"))

        # Verify 100% offline: no external http:// or https:// <script> or <link> tags
        self.assertIsNone(
            re.search(r"<script\b[^>]*\bsrc\s*=\s*['\"]?https?://", html_text, re.IGNORECASE)
        )
        self.assertIsNone(
            re.search(r"<link\b[^>]*\bhref\s*=\s*['\"]?https?://", html_text, re.IGNORECASE)
        )
        self.assertNotIn("https://", html_text)
        self.assertNotIn("http://", html_text)

        # 2) --format html --output <custom_path>
        custom_html = self.root / "custom_dash.html"
        cp_custom = self.run_cli(
            "--vault", str(self.vault), "catalog", "--format", "html", "--output", str(custom_html)
        )
        self.assertEqual(cp_custom.returncode, 0, msg=cp_custom.stderr)
        self.assertTrue(custom_html.is_file())
        self.assertTrue(custom_html.read_text(encoding="utf-8").lstrip().lower().startswith("<!doctype html>"))

        # 3) --format both writes both vault/SKILLS.md and vault/DASHBOARD.html
        dash_path.unlink()
        cp_both = self.run_cli("--vault", str(self.vault), "catalog", "--format", "both")
        self.assertEqual(cp_both.returncode, 0, msg=cp_both.stderr)
        self.assertTrue((self.vault / "SKILLS.md").is_file())
        self.assertTrue(dash_path.is_file())

        # 4) --format both --output ... exits 1 cleanly
        cp_both_out = self.run_cli(
            "--vault", str(self.vault), "catalog", "--format", "both", "--output", str(custom_html)
        )
        self.assertEqual(cp_both_out.returncode, 1)
        self.assertIn("Error:", cp_both_out.stderr)
        self.assertNotIn("Traceback", cp_both_out.stderr)

        # 5) --format html --output <existing_dir> exits 1 cleanly with no stray temp files
        existing_dir = self.root / "html_dir"
        existing_dir.mkdir()
        cp_dir = self.run_cli(
            "--vault", str(self.vault), "catalog", "--format", "html", "--output", str(existing_dir)
        )
        self.assertEqual(cp_dir.returncode, 1)
        self.assertIn("Error:", cp_dir.stderr)
        self.assertNotIn("Traceback", cp_dir.stderr)
        self.assertEqual(list(existing_dir.iterdir()), [])
        with self.assertRaises(ValueError):
            write_dashboard_html(self.vault, load_manifest(self.vault), output_path=existing_dir)

    def test_dashboard_html_xss_safety_and_embedded_json_accuracy(self) -> None:
        init_vault(self.vault)
        proj = self.root / "xss_proj"
        proj.mkdir()
        add_project(self.vault, proj, name="xss_proj")

        xss_payload = "</script><img src=x onerror=alert(1)>"
        rule_text = f"# Project Rule\nDangerous string: {xss_payload}\n"
        (self.vault / "projects" / "xss_proj" / "AGENTS.md").write_text(rule_text, encoding="utf-8")
        (self.vault / "global" / "AGENTS.md").write_bytes(b"g" * 1000)

        self._create_library_skill(
            "steward-progress",
            f'---\nname: steward-progress\ndescription: "Skill desc {xss_payload}"\n---\nBody\n',
        )
        self._create_library_skill(
            "standby-skill",
            "---\nname: standby-skill\ndescription: Standby\n---\nBody\n",
        )
        self._create_library_agent(
            "code-auditor",
            (
                "---\n"
                "name: code-auditor\n"
                f'description: "Agent desc {xss_payload}"\n'
                "codex:\n"
                "  model: gpt-5.3-codex\n"
                "  model_reasoning_effort: high\n"
                "---\n"
                "Instructions.\n"
            ),
        )
        mount_asset(self.vault, "xss_proj", "steward-progress", alias="progress")
        mount_asset(self.vault, "xss_proj", "code-auditor", kind="agent", alias="auditor")

        # Sync global only so xss_proj targets remain missing in sync counts
        apply_sync(self.vault, load_manifest(self.vault), scope="global", no_catalog=True)

        html_out = render_dashboard_html(self.vault, load_manifest(self.vault))

        # XSS check: raw payload must never appear unescaped in HTML
        self.assertNotIn("</script><img", html_out)
        self.assertNotIn("<img src=x", html_out)
        self.assertNotIn("onerror=alert(1)>", html_out)

        # Extract embedded JSON payload and verify exact uncorrupted fields
        m = re.search(
            r'<script id="onerules-data" type="application/json">(.*?)</script>',
            html_out,
            re.DOTALL,
        )
        self.assertIsNotNone(m)
        assert m is not None
        data = json.loads(m.group(1))

        # Scope data, rule text, sync counts, and Codex/Antigravity size budgets
        scopes_by_id = {s["id"]: s for s in data["scopes"]}
        proj_scope = scopes_by_id["xss_proj"]
        self.assertEqual(proj_scope["rule"]["text"], rule_text)
        self.assertEqual(proj_scope["rule"]["bytes"], len(rule_text.encode("utf-8")))
        self.assertEqual(proj_scope["rule"]["antigravity_limit"], ANTIGRAVITY_RULE_MAX_BYTES)
        self.assertEqual(proj_scope["rule"]["codex_limit"], CODEX_DOC_MAX_BYTES)
        self.assertEqual(
            proj_scope["rule"]["codex_chain_bytes"],
            1000 + len(rule_text.encode("utf-8")),
        )
        self.assertGreater(proj_scope["sync"]["missing"], 0)
        self.assertEqual(scopes_by_id["global"]["sync"]["up_to_date"], 3)

        # Mounted skills & aliases
        skills_by_name = {s["name"]: s for s in data["skills"]}
        self.assertEqual(
            skills_by_name["steward-progress"]["description"],
            f"Skill desc {xss_payload}",
        )
        self.assertTrue(skills_by_name["steward-progress"]["mounted"])
        self.assertEqual(
            skills_by_name["steward-progress"]["cells"]["xss_proj"],
            [{"type": "mount", "target_name": "progress", "aliased": True}],
        )
        self.assertFalse(skills_by_name["standby-skill"]["mounted"])

        # Mounted agents & Codex model metadata
        agents_by_id = {a["id"]: a for a in data["agents"]}
        auditor = agents_by_id["code-auditor"]
        self.assertEqual(auditor["description"], f"Agent desc {xss_payload}")
        self.assertEqual(auditor["codex_model"], "gpt-5.3-codex")
        self.assertEqual(auditor["codex_reasoning"], "high")
        self.assertEqual(
            auditor["mounts"],
            [{"scope": "xss_proj", "target_name": "auditor", "aliased": True, "origin": "library"}],
        )

    def test_dashboard_html_skips_vault_symlink_escapes(self) -> None:
        init_vault(self.vault)
        proj = self.root / "symdash"
        proj.mkdir()
        add_project(self.vault, proj, name="symdash")

        ext_rule = self.root / "ext_rule.md"
        ext_rule.write_text("LEAKED_RULE_SECRET\n", encoding="utf-8")
        ext_skill_dir = self.root / "ext_skill"
        ext_skill_dir.mkdir()
        (ext_skill_dir / "SKILL.md").write_text(
            "---\nname: ext\ndescription: LEAKED_SKILL_DIR_SECRET\n---\nBody\n", encoding="utf-8"
        )
        ext_skill_md = self.root / "ext_skill.md"
        ext_skill_md.write_text(
            "---\nname: ext2\ndescription: LEAKED_SKILL_MD_SECRET\n---\nBody\n", encoding="utf-8"
        )
        ext_agent_md = self.root / "ext_agent.md"
        ext_agent_md.write_text(
            "---\nname: extag\ndescription: LEAKED_AGENT_SECRET\n---\nBody\n", encoding="utf-8"
        )

        # 1) Escaping symlinks in library (skills/ & agents/) are safely skipped by render_dashboard_html
        (self.vault / "skills" / "escape-skill-dir").symlink_to(ext_skill_dir)
        escape_skill = self.vault / "skills" / "escape-skill-file"
        escape_skill.mkdir()
        (escape_skill / "SKILL.md").symlink_to(ext_skill_md)
        (self.vault / "agents" / "escape-agent.md").symlink_to(ext_agent_md)

        html_out = render_dashboard_html(self.vault, load_manifest(self.vault))
        self.assertNotIn("LEAKED_SKILL_DIR_SECRET", html_out)
        self.assertNotIn("LEAKED_SKILL_MD_SECRET", html_out)
        self.assertNotIn("LEAKED_AGENT_SECRET", html_out)
        self.assertNotIn("escape-skill-dir", html_out)
        self.assertNotIn("escape-agent", html_out)

        # 2) Escaping symlink in local scope agent dir fails cleanly without leaking or writing DASHBOARD.html
        local_esc_agent = self.vault / "global" / "agents" / "local-escape-agent.md"
        local_esc_agent.symlink_to(ext_agent_md)
        cp_ag = self.run_cli("--vault", str(self.vault), "catalog", "--format", "html")
        self.assertEqual(cp_ag.returncode, 1)
        self.assertIn("Error:", cp_ag.stderr)
        self.assertNotIn("LEAKED_AGENT_SECRET", cp_ag.stdout + cp_ag.stderr)
        self.assertFalse((self.vault / "DASHBOARD.html").exists())
        local_esc_agent.unlink()

        # 3) Symlinked rule file pointing outside vault: _read_safe_rule_info refuses to read & CLI fails cleanly
        proj_rule = self.vault / "projects" / "symdash" / "AGENTS.md"
        proj_rule.unlink()
        proj_rule.symlink_to(ext_rule)
        with self.assertRaises(ManifestError):
            _read_safe_rule_info(
                self.vault, self.vault.resolve(), "projects/symdash/AGENTS.md", "projects.symdash.rules"
            )
        cp_rule = self.run_cli("--vault", str(self.vault), "catalog", "--format", "html")
        self.assertEqual(cp_rule.returncode, 1)
        self.assertIn("Error:", cp_rule.stderr)
        self.assertNotIn("LEAKED_RULE_SECRET", cp_rule.stdout + cp_rule.stderr)
        self.assertFalse((self.vault / "DASHBOARD.html").exists())

    def test_catalog_html_readonly_invariant_on_vault_and_targets(self) -> None:
        init_vault(self.vault)
        proj = self.root / "ro_proj"
        proj.mkdir()
        add_project(self.vault, proj, name="ro_proj")
        self._create_library_skill("ro-sk", "---\nname: ro-sk\ndescription: Read only\n---\nBody\n")
        self._create_library_agent("ro-ag", "---\nname: ro-ag\ndescription: Read only\n---\nAct.\n")
        mount_asset(self.vault, "ro_proj", "ro-sk")
        mount_asset(self.vault, "ro_proj", "ro-ag", kind="agent")
        apply_sync(self.vault, load_manifest(self.vault), no_catalog=True)

        snap_global = _snapshot_tree(self.vault / "global")
        snap_projects = _snapshot_tree(self.vault / "projects")
        snap_skills = _snapshot_tree(self.vault / "skills")
        snap_agents = _snapshot_tree(self.vault / "agents")
        snap_target_home = _snapshot_tree(self.home)
        snap_target_proj = _snapshot_tree(proj)

        cp = self.run_cli("--vault", str(self.vault), "catalog", "--format", "html")
        self.assertEqual(cp.returncode, 0, msg=cp.stderr)
        self.assertTrue((self.vault / "DASHBOARD.html").is_file())

        self.assertEqual(_snapshot_tree(self.vault / "global"), snap_global)
        self.assertEqual(_snapshot_tree(self.vault / "projects"), snap_projects)
        self.assertEqual(_snapshot_tree(self.vault / "skills"), snap_skills)
        self.assertEqual(_snapshot_tree(self.vault / "agents"), snap_agents)
        self.assertEqual(_snapshot_tree(self.home), snap_target_home)
        self.assertEqual(_snapshot_tree(proj), snap_target_proj)

    def test_dashboard_ux_refactor_sections_collapsible_diagnostics_and_js_syntax(self) -> None:
        init_vault(self.vault)
        proj = self.root / "ux_proj"
        proj.mkdir()
        add_project(self.vault, proj, name="ux_proj")

        # Trigger Codex 32KB warning: global (15,000 B) + ux_proj (20,000 B) = 35,000 B > 32,768 B
        (self.vault / "global" / "AGENTS.md").write_bytes(b"g" * 15_000)
        (self.vault / "projects" / "ux_proj" / "AGENTS.md").write_bytes(b"p" * 20_000)

        self._create_library_skill(
            "constructor",
            "---\nname: constructor\ndescription: Prototype-safe name check\n---\nBody\n",
        )
        mount_asset(self.vault, "global", "constructor")
        apply_sync(self.vault, load_manifest(self.vault), no_catalog=True)

        html_out = render_dashboard_html(self.vault, load_manifest(self.vault))

        # 1. Global vs Projects separation, collapsible matrix controls, prototype-safe JS, zero innerHTML
        self.assertIn("全局基线（Global）", html_out)
        self.assertIn("项目目录（Projects", html_out)
        self.assertIn("展开全部简介", html_out)
        self.assertIn("收起全部简介", html_out)
        self.assertIn("Object.prototype.hasOwnProperty.call", html_out)
        self.assertIn("Object.create(null)", html_out)
        self.assertNotIn("innerHTML", html_out)

        # 2. Embedded JSON payload: localized Chinese Codex 32KB warning + stacked bar fields
        data_match = re.search(
            r'<script id="onerules-data" type="application/json">(.*?)</script>',
            html_out,
            re.DOTALL,
        )
        self.assertIsNotNone(data_match)
        assert data_match is not None
        data = json.loads(data_match.group(1))

        loc_warnings = data.get("localized_warnings", [])
        self.assertTrue(loc_warnings)
        codex_warns = [w for w in loc_warnings if "Codex" in w.get("title", "")]
        self.assertTrue(codex_warns, msg=loc_warnings)
        self.assertEqual(codex_warns[0]["scope"], "ux_proj")
        self.assertTrue(codex_warns[0]["body"])
        self.assertTrue(codex_warns[0]["suggestion"])

        scopes_by_id = {s["id"]: s for s in data["scopes"]}
        self.assertTrue(scopes_by_id["global"]["is_global"])
        self.assertFalse(scopes_by_id["ux_proj"]["is_global"])
        self.assertTrue(scopes_by_id["ux_proj"]["has_issue"])
        self.assertEqual(scopes_by_id["ux_proj"]["rule"]["global_bytes"], 15_000)
        self.assertEqual(scopes_by_id["ux_proj"]["rule"]["bytes"], 20_000)
        self.assertEqual(scopes_by_id["ux_proj"]["rule"]["codex_chain_bytes"], 35_000)

        # Prototype-safe skill entry ('constructor') present cleanly
        skills_by_name = {s["name"]: s for s in data["skills"]}
        self.assertIn("constructor", skills_by_name)
        self.assertTrue(skills_by_name["constructor"]["inherited_from_global"])

        # 3. Validate inline <script> JavaScript syntax with `node --check` if available
        js_match = re.search(
            r'<script id="onerules-data" type="application/json">.*?</script>\s*<script>(.*?)</script>',
            html_out,
            re.DOTALL,
        )
        self.assertIsNotNone(js_match)
        assert js_match is not None
        node_bin = shutil.which("node")
        if node_bin is not None:
            js_file = self.root / "dashboard_check.js"
            js_file.write_text(js_match.group(1), encoding="utf-8")
            cp_node = subprocess.run(
                [node_bin, "--check", str(js_file)],
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(cp_node.returncode, 0, msg=cp_node.stderr)





if __name__ == "__main__":
    unittest.main()
