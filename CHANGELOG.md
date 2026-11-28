# Changelog

All notable changes to this project will be documented in this file.

## [0.2.0] - 2026-11-28

### Added
- **Unified Skill & Agent Library**: Added top-level `skills/` and `agents/` library directories under `~/.onerules/` (`skills_library` and `agents_library` in `manifest.json`, keeping `version: 1` full backward compatibility with `v0.1.0`).
- **Declarative Per-Scope Mounting & Aliases**: Both `global` and `projects.<id>` now support declarative `skills` and `agents` mount lists (`"name"` or `{"source": "<name>", "as": "<alias>"}`).
- **In-Memory Alias Frontmatter Rewriting**: Aliased skills (`SKILL.md`) and aliased agents (`.md` and compiled Codex `.toml`) rewrite `name:` in memory for target files while keeping the vault source untouched.
- **Mount / Unmount CLI Commands**: Added `onerules mount <scope> <name> [--kind skill|agent] [--as ALIAS]` and `onerules unmount <scope> <target_name> [--kind skill|agent]`.
- **Library Adoption Flag**: Added `--library` to `adopt-global` and `adopt` to import discovered skills/agents into the unified library (with byte-identical deduplication) and automatically mount them onto the scope in `manifest.json`.
- **Visual Skill Assembly Catalog (`SKILLS.md`)**: Added `onerules/catalog.py` and `onerules catalog [--output PATH]` to generate a Markdown assembly matrix, per-scope inventory, and unmounted-backup list at `~/.onerules/SKILLS.md` (auto-refreshed after non-dry-run `sync`, unless `--no-catalog` is passed).
- **Project Design Rules (`AGENTS.md`)**: Added `AGENTS.md` documenting product positioning, architectural invariants, collaborative separation of concerns, and the `v0.3` roadmap.

## [0.1.0] - 2026-11-28

### Added
- Initial public release of `onerules`, a zero-dependency Python (>= 3.10) one-way configuration distributor for **Claude Code**, **Codex CLI**, and **Antigravity (`agy`)**.
- Two-layer vault organization (`~/.onerules/global/` and `~/.onerules/projects/<id>/`) with `manifest.json` schema validation and `.state.json` SHA-256 drift tracking.
- Standard-library Markdown + YAML frontmatter parser and Codex `.toml` compiler (`agents_codec.py`) with `tomllib` round-trip self-verification on Python 3.11+ and isolation of non-`codex:` model fields.
- One-way sync engine (`syncer.py`) with atomic writes, POSIX executable mode preservation/drift detection, symlink & symlinked-parent conflict guards, `--dry-run`, `--force`, `--prune`, `diff`, and `detach [--clean]`.
- Migration commands `adopt-global` and `adopt` with automatic timestamped backups in `backups/`, symlink dereferencing for skills, and automatic skipping of non-skill directories missing `SKILL.md` (such as Claude Code's internal `synced/`).
- Read-only `status` diagnostics (`checker.py`) checking per-scope sync state, Antigravity (24 KB) and Codex (32 KB) rule size limits, legacy `~/CLAUDE.md` double-load risk, and nested non-shared-Git project inheritance divergence.
