"""Sync state tracking (.state.json) and SHA-256 hashing utilities."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

STATE_FILENAME = ".state.json"


class StateError(Exception):
    """Raised when .state.json is unreadable or malformed."""


@dataclass
class StateEntry:
    sha256: str
    source: str
    kind: str
    scope: str
    tools: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "sha256": self.sha256,
            "source": self.source,
            "kind": self.kind,
            "scope": self.scope,
            "tools": list(self.tools),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any], key_label: str = "") -> "StateEntry":
        if not isinstance(raw, dict):
            raise StateError(f"Invalid state entry for {key_label!r}: must be a JSON object.")

        required_strs: dict[str, str] = {}
        for field_name in ("sha256", "source", "kind", "scope"):
            if field_name not in raw:
                raise StateError(
                    f"Missing required field '{field_name}' in state entry for {key_label!r}."
                )
            val = raw[field_name]
            if not isinstance(val, str) or not val:
                raise StateError(
                    f"Invalid field '{field_name}' in state entry for {key_label!r}: must be a non-empty string."
                )
            required_strs[field_name] = val

        if "tools" not in raw:
            raise StateError(
                f"Missing required field 'tools' in state entry for {key_label!r}."
            )
        raw_tools = raw["tools"]
        if not isinstance(raw_tools, list) or not all(
            isinstance(t, str) and bool(t) for t in raw_tools
        ):
            raise StateError(
                f"Invalid field 'tools' in state entry for {key_label!r}: must be a list of strings."
            )

        return cls(
            sha256=required_strs["sha256"],
            source=required_strs["source"],
            kind=required_strs["kind"],
            scope=required_strs["scope"],
            tools=list(raw_tools),
        )


def sha256_bytes(data: bytes) -> str:
    """Compute hex SHA-256 digest of raw bytes."""
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    """Compute hex SHA-256 digest of a file on disk."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(65536):
            digest.update(chunk)
    return digest.hexdigest()


def load_state(vault_dir: Path) -> dict[str, StateEntry]:
    """Load .state.json mapping target_abs_path -> StateEntry."""
    state_path = vault_dir / STATE_FILENAME
    if not state_path.exists():
        return {}
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise StateError(f"Failed to read {state_path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise StateError(f"Invalid {state_path}: root must be a JSON object.")

    # Support optional {"version": 1, "files": {...}} envelope if encountered,
    # while storing direct {target_abs_path: {...}} mapping.
    if "files" in raw and isinstance(raw["files"], dict) and "version" in raw:
        raw_entries = raw["files"]
    else:
        raw_entries = raw

    entries: dict[str, StateEntry] = {}
    for target_path, item in raw_entries.items():
        if not isinstance(target_path, str) or not os.path.isabs(target_path):
            raise StateError(
                f"Invalid key in {state_path}: {target_path!r} must be an absolute path string."
            )
        entries[target_path] = StateEntry.from_dict(item, key_label=target_path)
    return entries


def save_state(vault_dir: Path, entries: dict[str, StateEntry]) -> None:
    """Atomically persist .state.json into vault_dir."""
    vault_dir.mkdir(parents=True, exist_ok=True)
    state_path = vault_dir / STATE_FILENAME
    payload = {k: entries[k].to_dict() for k in sorted(entries)}
    encoded = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{STATE_FILENAME}.", dir=str(vault_dir))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(encoded)
        os.replace(tmp_path, state_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
