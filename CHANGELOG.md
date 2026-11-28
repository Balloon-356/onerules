# Changelog

All notable changes to this project will be documented in this file.

## [0.1.0] - 2026-11-28

### Added
- Initial public release of `onerules`, a zero-dependency Python (>= 3.10) one-way configuration distributor for **Claude Code**, **Codex CLI**, and **Antigravity (`agy`)**.
- Two-layer vault organization (`~/.onerules/global/` and `~/.onerules/projects/<id>/`) with `manifest.json` schema validation and `.state.json` SHA-256 drift tracking.
- Standard-library Markdown + YAML frontmatter parser and Codex `.toml` compiler (`agents_codec.py`) with `tomllib` round-trip self-verification on Python 3.11+ and isolation of non-`codex:` model fields.
- One-way sync engine (`syncer.py`) with atomic writes, POSIX executable mode preservation/drift detection, symlink & symlinked-parent conflict guards, `--dry-run`, `--force`, `--prune`, `diff`, and `detach [--clean]`.
- Migration commands `adopt-global` and `adopt` with automatic timestamped backups in `backups/`, symlink dereferencing for skills, and automatic skipping of non-skill directories missing `SKILL.md` (such as Claude Code's internal `synced/`).
- Read-only `status` diagnostics (`checker.py`) checking per-scope sync state, Antigravity (24 KB) and Codex (32 KB) rule size limits, legacy `~/CLAUDE.md` double-load risk, and nested non-shared-Git project inheritance divergence.
