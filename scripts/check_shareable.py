#!/usr/bin/env python3
"""Check committed/staged content and prevent publishing private history."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys


def git(*args: str, data: bytes | None = None) -> bytes:
    return subprocess.check_output(["git", *args], input=data)


def is_local(name: str) -> bool:
    path = Path(name)
    if path.parts[0] in {"codespace", "projects", "local-records", "data", "logs"}:
        return True
    if name in {"requirements/register.md", "docs/project_context.yaml", "docs/workspace_policy.yaml"}:
        return True
    if ".harness-local" in path.parts or ".git" in path.parts:
        return True
    if path.name.startswith("config") and path.suffix in {".yaml", ".yml"}:
        return path.name not in {"config.example.yaml", "config.example.yml"}
    if path.name == ".env" or path.name.startswith(".env."):
        return path.name not in {".env.example", ".env.sample"}
    return any(path.name.endswith(s) for s in (
        ".local.yaml", ".local.yml", ".local.json", ".sqlite", ".sqlite3", ".db",
        ".pem", ".key", ".p12", ".pfx", ".bundle",
    ))


def entries(ref: str | None):
    args = ("ls-tree", "-r", "-z", ref) if ref else ("ls-files", "--stage", "-z")
    for entry in git(*args).split(b"\0"):
        if not entry:
            continue
        meta, name = entry.split(b"\t", 1)
        mode, second, third = meta.decode().split()
        oid = third if ref else second
        if not ref and third != "0":
            raise ValueError("Unmerged index; resolve conflicts first")
        yield mode, oid, name.decode("utf-8")


def check(refs: list[str | None], markers: list[str]) -> int:
    problems = set()
    seen_blobs = set()
    seen_paths = set()
    for ref in refs:
        for mode, oid, name in entries(ref):
            seen_paths.add(name)
            if is_local(name) or mode not in {"100644", "100755"}:
                problems.add(f"Local-only or unsupported file: {name}")
            if any(marker in name for marker in markers):
                problems.add(f"Local project reference in filename: {name}")
            if oid in seen_blobs or mode not in {"100644", "100755"}:
                continue
            seen_blobs.add(oid)
            content = git("cat-file", "blob", oid)
            text = content.decode("utf-8", errors="replace")
            if any(marker in text for marker in markers):
                problems.add(f"Local project/configuration reference: {name}")
            if any(("-----BEGIN " + kind + " PRIVATE KEY-----") in text
                   for kind in ("RSA", "EC", "OPENSSH")) or ("-----BEGIN " + "PRIVATE KEY-----") in text:
                problems.add(f"Private key content: {name}")
    # Also honor the repository's maintained ignore rules, including old records.
    if seen_paths:
        result = subprocess.run(
            ["git", "check-ignore", "--no-index", "-z", "--stdin"],
            input=("\0".join(sorted(seen_paths)) + "\0").encode(), capture_output=True,
        )
        if result.returncode not in (0, 1):
            raise ValueError("Unable to check ignore rules")
        for name in result.stdout.decode().split("\0"):
            if name:
                problems.add(f"Ignored file in shared history/index: {name}")
    if problems:
        print("\n".join(sorted(problems)), file=sys.stderr)
        return 1
    print(f"Shared content check passed: {len(seen_paths)} paths, {len(refs)} tree(s).")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--staged", action="store_true")
    group.add_argument("--history", metavar="REF")
    parser.add_argument("--pre-push", nargs=2, metavar=("REMOTE", "URL"))
    args = parser.parse_args()
    root = Path(git("rev-parse", "--show-toplevel").decode().strip())
    marker_path = root / "local-records/gitee-migration/private-markers.json"
    markers = json.loads(marker_path.read_text()) if marker_path.exists() else []
    if args.pre_push:
        allowed_res = subprocess.run(["git", "config", "--get", "sam.allowedRemote"], capture_output=True)
        allowed_remote = allowed_res.stdout.decode().strip() if allowed_res.returncode == 0 else ""
        if allowed_remote and args.pre_push[1] != allowed_remote:
            raise ValueError("Only the configured sam.allowedRemote destination is permitted")
        refs = []
        for line in sys.stdin:
            local_ref, oid, remote_ref, _ = line.split()
            if local_ref != "refs/heads/main" or remote_ref != "refs/heads/main" or set(oid) == {"0"}:
                raise ValueError("Only main -> main is permitted; no deletion, tags or private branches")
            refs.append(oid)
        if not refs:
            return 0
        anchor = git("config", "--get", "sam.publicRoot").decode().strip()
        if not anchor:
            raise ValueError("Install the SAM public-root setting before pushing")
        for ref in refs:
            roots = git("rev-list", "--max-parents=0", ref).decode().splitlines()
            if roots != [anchor]:
                raise ValueError("Ref contains an unapproved root/history; old local history must stay private")
    else:
        refs = [args.history] if args.history else []
    commits = sorted({commit for ref in refs for commit in git("rev-list", ref).decode().splitlines()})
    for commit in commits:
        message = git("show", "-s", "--format=%B", commit).decode()
        if any(marker in message for marker in markers):
            raise ValueError("Local project/configuration reference in commit message")
    return check(commits if refs else [None], markers)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        print(f"Sharing check failed: {error}", file=sys.stderr)
        sys.exit(1)
