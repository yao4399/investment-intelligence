#!/usr/bin/env python3
"""Write a reproducible, secret-free manifest for the deployed runtime code."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import subprocess


ALLOWED_SUFFIXES = {".py", ".sh", ".plist", ".applescript"}
EXCLUDED_PARTS = {"data", "reports", "logs", "accounts", "__pycache__"}


def build_manifest(root: Path) -> dict:
    root = root.resolve()
    files = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.suffix not in ALLOWED_SUFFIXES:
            continue
        relative = path.relative_to(root)
        if EXCLUDED_PARTS.intersection(relative.parts):
            continue
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        files.append({"path": relative.as_posix(), "sha256": digest})
    aggregate = hashlib.sha256()
    for item in files:
        aggregate.update(item["path"].encode("utf-8"))
        aggregate.update(b"\0")
        aggregate.update(item["sha256"].encode("ascii"))
        aggregate.update(b"\n")
    tree_hash = aggregate.hexdigest()
    try:
        git_commit = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            check=True, capture_output=True, text=True, timeout=5,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        git_commit = None
    return {
        "schema_version": "runtime-build-manifest-v1",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "root": str(root),
        "git_commit": git_commit,
        "source_tree_sha256": tree_hash,
        "build_id": git_commit or ("tree-" + tree_hash[:20]),
        "file_count": len(files),
        "files": files,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    payload = build_manifest(args.root)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    import os
    import uuid
    temporary = args.output.parent / (".%s.%d.%s.tmp" % (args.output.name, os.getpid(), uuid.uuid4().hex[:8]))
    try:
        with temporary.open("w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, args.output)
    finally:
        if temporary.exists():
            temporary.unlink()
    print(json.dumps({key: payload[key] for key in (
        "build_id", "source_tree_sha256", "file_count"
    )}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
