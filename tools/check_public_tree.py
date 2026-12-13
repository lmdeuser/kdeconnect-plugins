#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Dmitriy Volkov <dennshield@duck.com>
# SPDX-License-Identifier: GPL-2.0-only OR GPL-3.0-only OR LicenseRef-KDE-Accepted-GPL

"""Scan repository files to prevent secrets, private infrastructure details,
Cyrillic text, paid CI workflows, or binary artifacts from entering the public tree.
"""

import argparse
import ipaddress
import os
import re
import subprocess
import sys
from pathlib import Path

IPV4_RE = re.compile(rb"\b(?:[0-9]{1,3}\.){3}[0-9]{1,3}\b")
CYRILLIC_RE = re.compile(r"[\u0400-\u04FF]")

# Build local-path regexes dynamically so this module never triggers itself.
HOME_PATH_RE = re.compile(rb"/" + rb"home/" + rb"[^/\s\"'`]+")
SRV_TEMP_RE = re.compile(rb"/" + rb"srv/" + rb"temp\b")
DUCKDNS_RE = re.compile(rb"(?i)\.duck" + rb"dns\.org\b")
PERSONAL_EMAIL_RE = re.compile(
    rb"(?i)@(?:[a-z0-9-]+\.)?(?:yan" + rb"dex\.ru|ya\.ru|mail\.ru)\b"
)

SECRET_PATTERNS = [
    re.compile(rb"-----BEGIN (?:RSA |EC |DSA |OPENSSH )?PRIVATE KEY-----"),
    re.compile(rb"gh[pousr]_[A-Za-z0-9_]{20,}"),
    re.compile(rb"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(rb"glpat-[A-Za-z0-9_-]{16,}"),
    re.compile(rb"(?i)(?:password|secret|token)\s*[=:]\s*[\"'][^\"']{8,}[\"']"),
]

FORBIDDEN_SUFFIXES = (
    ".deb",
    ".ddeb",
    ".udeb",
    ".dsc",
    ".changes",
    ".buildinfo",
    ".apk",
    ".aab",
    ".keystore",
    ".jks",
    ".pem",
    ".key",
    ".zip",
    ".tgz",
    ".tar.gz",
    ".tar.xz",
    ".tar.bz2",
    ".tar.zst",
)


def _collect_staged_entries(root: Path) -> tuple[list[tuple[str, bytes]], list[str]]:
    raw = subprocess.check_output(["git", "-C", str(root), "ls-files", "-s", "-z"])
    entries: list[tuple[str, bytes]] = []
    issues: list[str] = []
    for item in raw.split(b"\0"):
        if not item:
            continue
        meta_part, _, rel_bytes = item.partition(b"\t")
        if not rel_bytes:
            continue
        mode = meta_part.decode("ascii", errors="replace").split()[0]
        rel = rel_bytes.decode("utf-8")
        if mode == "120000":
            issues.append(f"{rel}: symlink (mode 120000) is prohibited in public tree")
            continue
        if mode == "160000":
            issues.append(f"{rel}: submodule gitlink (mode 160000) is prohibited in public tree")
            continue
        data = subprocess.check_output(["git", "-C", str(root), "show", f":{rel}"])
        entries.append((rel, data))
    return entries, issues


def _collect_worktree_entries(
    root: Path,
    skip_state_dir: bool,
) -> tuple[list[tuple[str, bytes]], list[str]]:
    entries: list[tuple[str, bytes]] = []
    issues: list[str] = []
    for dirpath, dirs, files in os.walk(root):
        current = Path(dirpath)
        skipped_dirs = {".git", "__pycache__"}
        if current == root and skip_state_dir:
            skipped_dirs.update({".state", "upstreams", "worktrees", "LICENSES"})
        kept_dirs: list[str] = []
        for d in sorted(dirs):
            if d in skipped_dirs:
                continue
            dpath = current / d
            if dpath.is_symlink():
                rel = dpath.relative_to(root).as_posix()
                issues.append(f"{rel}: symlink is prohibited in public tree")
                continue
            kept_dirs.append(d)
        dirs[:] = kept_dirs
        for name in sorted(files):
            if current == root and skip_state_dir and name == "LICENSES":
                continue
            if name.endswith((".pyc", ".pyo")):
                continue
            path = current / name
            if path.is_symlink():
                rel = path.relative_to(root).as_posix()
                issues.append(f"{rel}: symlink is prohibited in public tree")
                continue
            if not path.is_file():
                continue
            rel = path.relative_to(root).as_posix()
            entries.append((rel, path.read_bytes()))
    entries.sort(key=lambda item: item[0])
    return entries, issues


def _iter_staged_entries(root: Path) -> list[tuple[str, bytes]]:
    return _collect_staged_entries(root)[0]


def _iter_worktree_entries(root: Path, skip_state_dir: bool) -> list[tuple[str, bytes]]:
    return _collect_worktree_entries(root, skip_state_dir=skip_state_dir)[0]


def _check_path_policy(rel: str, skip_state_dir: bool) -> str | None:
    lower = rel.lower()
    if rel == ".github/workflows" or rel.startswith(".github/workflows/"):
        return f"{rel}: GitHub Actions workflows are prohibited (paid runners)"
    if not skip_state_dir and (
        rel in (".state", "upstreams", "worktrees")
        or rel.startswith((".state/", "upstreams/", "worktrees/"))
    ):
        return f"{rel}: untracked .state/upstreams/worktrees files must not be published"
    if rel.endswith(FORBIDDEN_SUFFIXES) or lower.endswith(FORBIDDEN_SUFFIXES):
        return f"{rel}: binary, package, archive, or key artifact is prohibited"
    name = Path(rel).name
    if (name == ".env" or name.startswith(".env.")) and name != ".env.example":
        return f"{rel}: environment secret file is prohibited"
    return None


def _load_external_denylist(denylist_path: Path | None = None) -> list[bytes]:
    if denylist_path is not None:
        candidate = denylist_path
    elif "PUBLIC_TREE_DENYLIST" in os.environ:
        env_val = os.environ["PUBLIC_TREE_DENYLIST"].strip()
        if not env_val:
            return []
        candidate = Path(env_val)
    else:
        candidate = Path.home() / ".config" / "git" / "public-push-denylist.txt"

    if not candidate.is_file():
        return []
    terms: list[bytes] = []
    for raw in candidate.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        terms.append(line.lower().encode("utf-8"))
    return terms


def _check_content_policy(
    rel: str,
    data: bytes,
    denylist_terms: list[bytes] | None = None,
) -> list[str]:
    issues: list[str] = []
    if b"\x00" in data:
        issues.append(f"{rel}: contains binary NUL bytes")
        return issues

    if HOME_PATH_RE.search(data):
        issues.append(f"{rel}: contains local home directory path")
    if SRV_TEMP_RE.search(data):
        issues.append(f"{rel}: contains local workstation scratch path")
    if DUCKDNS_RE.search(data):
        issues.append(f"{rel}: contains dynamic DNS domain")
    if PERSONAL_EMAIL_RE.search(data):
        issues.append(f"{rel}: contains personal email domain")
    if denylist_terms:
        lowered = data.lower()
        for term in denylist_terms:
            if term in lowered:
                issues.append(f"{rel}: matched external private denylist term")
                break

    for pattern in SECRET_PATTERNS:
        if pattern.search(data):
            issues.append(f"{rel}: matched secret or private key pattern")
            break

    for match in IPV4_RE.findall(data):
        try:
            addr = ipaddress.ip_address(match.decode("ascii"))
        except ValueError:
            continue
        if not addr.is_global:
            issues.append(f"{rel}: contains non-global IPv4 address")
            break

    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        issues.append(f"{rel}: is not valid UTF-8 text")
        return issues

    if CYRILLIC_RE.search(text):
        issues.append(f"{rel}: contains Cyrillic text (public tree must be English-only)")

    return issues


def scan_repository(
    root: Path,
    staged_only: bool = True,
    skip_state_dir: bool = False,
    denylist_path: Path | None = None,
) -> list[str]:
    """Return a list of policy violation descriptions for the given repository."""
    if staged_only:
        entries, issues = _collect_staged_entries(root)
    else:
        entries, issues = _collect_worktree_entries(root, skip_state_dir=skip_state_dir)

    denylist_terms = _load_external_denylist(denylist_path=denylist_path)

    for rel, data in entries:
        path_issue = _check_path_policy(rel, skip_state_dir=skip_state_dir if not staged_only else False)
        if path_issue:
            issues.append(path_issue)
            continue
        if rel.startswith("LICENSES/"):
            continue
        issues.extend(_check_content_policy(rel, data, denylist_terms=denylist_terms))
    return issues


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate public repository tree safety")
    parser.add_argument(
        "--root",
        type=Path,
        default=Path.cwd(),
        help="Repository root directory (default: current working directory)",
    )
    parser.add_argument(
        "--worktree",
        action="store_true",
        help="Scan non-.state working tree files instead of the Git index",
    )
    args = parser.parse_args()

    issues = scan_repository(
        args.root.resolve(),
        staged_only=not args.worktree,
        skip_state_dir=args.worktree,
    )
    if issues:
        print("Public tree check rejected:", file=sys.stderr)
        for item in issues:
            print(f"  - {item}", file=sys.stderr)
        return 1

    print("Public tree check passed; review the complete diff before pushing.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
