"""Machine-specific workspace policy; never stored in the shared repository."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

import yaml


@dataclass(frozen=True)
class WorkspaceSettings:
    # null means the registered project is readable; a mapping restricts it.
    projects: dict = field(default_factory=dict)
    private_files: tuple[str, ...] = ()
    approver_name: str = ""
    system_prompt: str = ""


def _relative_path(value: object) -> str:
    if (not isinstance(value, str) or not value or "\\" in value
            or PurePosixPath(value).is_absolute()
            or any(part in {"", ".", ".."} for part in value.split("/"))):
        raise ValueError("Invalid relative workspace policy path")
    return value


def load_workspace_settings(root: Path) -> WorkspaceSettings:
    path = root / "docs/workspace_policy.yaml"
    if not path.exists():
        return WorkspaceSettings()
    # Invalid configuration fails closed. Never include its contents in errors.
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or set(raw) - {
            "projects", "private_files", "approver_name", "system_prompt"
        }:
            raise ValueError
        projects = raw.get("projects", {})
        if not isinstance(projects, dict):
            raise ValueError
        for group, rule in projects.items():
            if "/" in _relative_path(group) or group.startswith("."):
                raise ValueError
            if rule is None:
                continue
            if not isinstance(rule, dict) or set(rule) - {"files", "markdown_dirs"}:
                raise ValueError
            for values in rule.values():
                if not isinstance(values, list):
                    raise ValueError
                for value in values:
                    _relative_path(value)
        private_files = raw.get("private_files", [])
        if not isinstance(private_files, list):
            raise ValueError
        for value in private_files:
            if "/" in _relative_path(value):
                raise ValueError
        approver = raw.get("approver_name", "")
        prompt = raw.get("system_prompt", "")
        if not isinstance(approver, str) or not isinstance(prompt, str):
            raise ValueError
        return WorkspaceSettings(projects, tuple(private_files), approver.strip(), prompt)
    except (OSError, ValueError, TypeError, yaml.YAMLError):
        raise ValueError("Invalid local workspace policy; check docs/workspace_policy.yaml") from None
