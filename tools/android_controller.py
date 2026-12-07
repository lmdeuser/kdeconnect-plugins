#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Dmitriy Volkov <dennshield@duck.com>
# SPDX-License-Identifier: GPL-2.0-only OR GPL-3.0-only OR LicenseRef-KDE-Accepted-GPL

"""Workstation Android APK auto-rebuild controller and manual ADB installer."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Mapping, Sequence

try:
    from tools.check_kde_compliance import check_upstream_branch
    from tools.plugin_registry import active_android_plugins, load_registry
    from tools.upstream_sync import (
        PluginStackEntry,
        SCRUBBED_ENV_KEYS,
        SHA40_RE,
        compute_stack_fingerprint,
        query_remote_head,
        run_git_hardened,
        synthesize_plugin_stack,
        validate_remote_url,
    )
except ImportError:
    from check_kde_compliance import check_upstream_branch
    from plugin_registry import active_android_plugins, load_registry
    from upstream_sync import (
        PluginStackEntry,
        SCRUBBED_ENV_KEYS,
        SHA40_RE,
        compute_stack_fingerprint,
        query_remote_head,
        run_git_hardened,
        synthesize_plugin_stack,
        validate_remote_url,
    )

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / ".state"
ANDROID_UPSTREAM_URL = "https://invent.kde.org/network/kdeconnect-android.git"
DEFAULT_APK_REL_PATH = Path("build/outputs/apk/debug/kdeconnect-android-debug.apk")
DEFAULT_BUILD_MODE = "debug"
DEFAULT_GRADLE_JVMARGS = "-Xmx2048m -XX:MaxMetaspaceSize=640m"
DEFAULT_GRADLE_WORKERS = 2
DEFAULT_KEEP_APKS = 1

APKSIGNER_OK_RE = re.compile(r"(?m)(?:^|\s)Verifies\s*$")
VERSION_NUM_RE = re.compile(r"\d+")
SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


@dataclass(frozen=True)
class WorkstationConfig:
    root: Path
    state_dir: Path
    registry_path: Path
    android_src: Path | None
    android_sdk_root: Path | None
    tmpdir: Path
    apk_out_dir: Path
    builder_repo_dir: Path
    java_home: Path | None
    gradle_user_home: Path


@dataclass(frozen=True)
class EnvCheckResult:
    ok: bool
    errors: list[str]
    details: dict[str, str]


def parse_local_env(env_path: Path) -> dict[str, str]:
    """Parse KEY=VALUE pairs from an untracked .state/local.env file."""
    values: dict[str, str] = {}
    if not env_path.is_file():
        return values
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        key, val = line.split("=", 1)
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        values[key.strip()] = val
    return values


def _expand_path(raw: str, base_dir: Path) -> Path:
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = base_dir / path
    return path.resolve()


def _version_sort_key(name: str) -> tuple[tuple[int, ...], str]:
    nums = tuple(int(part) for part in VERSION_NUM_RE.findall(name))
    return (nums, name)


def find_apksigner(android_sdk_root: Path | None, path_env: str | None = None) -> Path | None:
    """Locate the newest executable apksigner from Android SDK build-tools or PATH."""
    if android_sdk_root is not None:
        bt_dir = android_sdk_root / "build-tools"
        if bt_dir.is_dir():
            candidates = sorted(
                (entry for entry in bt_dir.iterdir() if entry.is_dir()),
                key=lambda entry: _version_sort_key(entry.name),
                reverse=True,
            )
            for version_dir in candidates:
                binary = version_dir / "apksigner"
                if binary.is_file() and os.access(binary, os.X_OK):
                    return binary
    found = shutil.which("apksigner", path=path_env)
    return Path(found) if found else None


def find_adb(android_sdk_root: Path | None, path_env: str | None = None) -> Path | None:
    """Locate executable adb from Android SDK platform-tools or PATH."""
    if android_sdk_root is not None:
        candidate = android_sdk_root / "platform-tools" / "adb"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    found = shutil.which("adb", path=path_env)
    return Path(found) if found else None


def find_java_home(
    explicit_java_home: str | None,
    env: Mapping[str, str],
    home_dir: Path | None = None,
) -> Path | None:
    """Resolve JAVA_HOME preferring explicit config, bundled Android Studio JBR, or system JDK."""
    home = home_dir or Path.home()
    candidates: list[Path] = []
    if explicit_java_home:
        candidates.append(Path(explicit_java_home).expanduser())
    if env.get("ANDROID_JAVA_HOME"):
        candidates.append(Path(env["ANDROID_JAVA_HOME"]).expanduser())
    if env.get("JAVA_HOME"):
        candidates.append(Path(env["JAVA_HOME"]).expanduser())
    candidates.extend(
        [
            Path("/opt/android-studio/jbr"),
            home / ".local" / "share" / "JetBrains" / "Toolbox" / "apps" / "android-studio" / "jbr",
            Path("/etc/java-config-2/current-system-vm"),
            Path("/usr/lib/jvm/default-java"),
        ]
    )
    for candidate in candidates:
        java_bin = candidate / "bin" / "java"
        if java_bin.is_file() and os.access(java_bin, os.X_OK):
            return candidate.resolve()

    which_java = shutil.which("java", path=env.get("PATH"))
    if which_java:
        resolved = Path(which_java).resolve()
        if len(resolved.parents) >= 2 and (resolved.parents[1] / "bin" / "java").is_file():
            return resolved.parents[1]
    return None


def resolve_workstation_config(
    *,
    root: Path = ROOT,
    state_dir: Path | None = None,
    registry_path: Path | None = None,
    env: Mapping[str, str] | None = None,
    android_src_override: Path | None = None,
    sdk_override: Path | None = None,
    tmpdir_override: Path | None = None,
    apk_out_override: Path | None = None,
) -> WorkstationConfig:
    """Resolve workstation Android build configuration from CLI flags, env, and .state/local.env."""
    resolved_root = root.resolve()
    resolved_state = (state_dir or (resolved_root / ".state")).resolve()
    resolved_registry = (registry_path or (resolved_root / "plugins.toml")).resolve()
    env_map = dict(os.environ if env is None else env)
    local_env = parse_local_env(resolved_state / "local.env")
    raw_xdg = env_map.get("XDG_CONFIG_HOME", "").strip()
    xdg_config_home = Path(raw_xdg).expanduser() if raw_xdg else (Path.home() / ".config")
    local_env.update(parse_local_env(xdg_config_home / "kdeconnect-plugins" / "local.env"))

    def _pick(key: str) -> str:
        return (env_map.get(key) or local_env.get(key) or "").strip()

    if android_src_override is not None:
        android_src: Path | None = android_src_override.expanduser().resolve()
    else:
        raw_src = _pick("KDECONNECT_ANDROID_SRC")
        android_src = _expand_path(raw_src, resolved_root) if raw_src else None

    if sdk_override is not None:
        sdk_root: Path | None = sdk_override.expanduser().resolve()
    else:
        raw_sdk = (
            env_map.get("ANDROID_SDK_ROOT")
            or env_map.get("ANDROID_HOME")
            or local_env.get("ANDROID_SDK_ROOT")
            or local_env.get("ANDROID_HOME")
            or ""
        ).strip()
        sdk_root = _expand_path(raw_sdk, resolved_root) if raw_sdk else None

    if tmpdir_override is not None:
        tmpdir = tmpdir_override.expanduser().resolve()
    else:
        raw_tmp = _pick("TMPDIR")
        tmpdir = _expand_path(raw_tmp, resolved_root) if raw_tmp else (resolved_state / "tmp")

    if apk_out_override is not None:
        apk_out_dir = apk_out_override.expanduser().resolve()
    else:
        raw_out = _pick("ANDROID_APK_OUT_DIR")
        apk_out_dir = _expand_path(raw_out, resolved_root) if raw_out else (resolved_state / "artifacts" / "android")

    raw_builder = _pick("ANDROID_BUILDER_DIR")
    builder_repo_dir = (
        _expand_path(raw_builder, resolved_root) if raw_builder else (tmpdir / "kdeconnect-android-builder")
    )

    raw_gradle_home = _pick("GRADLE_USER_HOME")
    gradle_user_home = (
        _expand_path(raw_gradle_home, resolved_root) if raw_gradle_home else (Path.home() / ".gradle")
    )

    java_home = find_java_home(_pick("ANDROID_JAVA_HOME") or _pick("JAVA_HOME") or None, env_map)

    return WorkstationConfig(
        root=resolved_root,
        state_dir=resolved_state,
        registry_path=resolved_registry,
        android_src=android_src,
        android_sdk_root=sdk_root,
        tmpdir=tmpdir,
        apk_out_dir=apk_out_dir,
        builder_repo_dir=builder_repo_dir,
        java_home=java_home,
        gradle_user_home=gradle_user_home,
    )


def verify_workstation_environment(
    config: WorkstationConfig,
    *,
    require_adb: bool = False,
    check_non_tmpfs: bool = True,
    path_env: str | None = None,
) -> EnvCheckResult:
    """Verify disk-backed TMPDIR, upstream Git checkout, Android SDK, JDK, and apksigner."""
    errors: list[str] = []
    details: dict[str, str] = {}

    try:
        config.tmpdir.mkdir(parents=True, exist_ok=True)
        probe = config.tmpdir / f".probe-{os.getpid()}-{time.time_ns()}"
        probe.write_text("ok\n", encoding="utf-8")
        probe.unlink(missing_ok=True)
    except OSError as exc:
        errors.append(f"TMPDIR is not writable ({config.tmpdir}): {exc}")
    else:
        details["tmpdir"] = str(config.tmpdir)
        if check_non_tmpfs and shutil.which("findmnt"):
            fstype = subprocess.run(
                ["findmnt", "-n", "-o", "FSTYPE", "-T", str(config.tmpdir)],
                capture_output=True,
                text=True,
                check=False,
            )
            if fstype.returncode == 0 and fstype.stdout.strip() == "tmpfs":
                errors.append(f"TMPDIR must be disk-backed, got tmpfs: {config.tmpdir}")
            elif fstype.returncode == 0:
                details["tmpdir_fstype"] = fstype.stdout.strip()

    if config.android_src is None:
        errors.append("KDECONNECT_ANDROID_SRC is not configured in environment or .state/local.env")
    elif not (config.android_src / ".git").exists():
        errors.append(f"Git checkout not found at KDECONNECT_ANDROID_SRC: {config.android_src}")
    else:
        details["android_src"] = str(config.android_src)

    if config.android_sdk_root is None or not config.android_sdk_root.is_dir():
        errors.append(f"ANDROID_SDK_ROOT directory not found: {config.android_sdk_root}")
    else:
        details["android_sdk_root"] = str(config.android_sdk_root)
        if not (config.android_sdk_root / "platforms").is_dir():
            errors.append(f"Android SDK platforms/ directory missing under {config.android_sdk_root}")

    apksigner = find_apksigner(config.android_sdk_root, path_env=path_env)
    if apksigner is None:
        errors.append("apksigner executable not found in ANDROID_SDK_ROOT/build-tools or PATH")
    else:
        details["apksigner"] = str(apksigner)

    if config.java_home is None or not (config.java_home / "bin" / "java").is_file():
        errors.append("JDK/JBR java executable not found (set JAVA_HOME or ANDROID_JAVA_HOME)")
    else:
        details["java_home"] = str(config.java_home)

    adb = find_adb(config.android_sdk_root, path_env=path_env)
    if adb is not None:
        details["adb"] = str(adb)
    elif require_adb:
        errors.append("adb executable not found in ANDROID_SDK_ROOT/platform-tools or PATH")

    details["apk_out_dir"] = str(config.apk_out_dir)
    details["builder_repo_dir"] = str(config.builder_repo_dir)
    details["gradle_user_home"] = str(config.gradle_user_home)

    return EnvCheckResult(ok=not errors, errors=errors, details=details)


def build_gradle_command(
    repo_dir: Path,
    tmpdir: Path,
    tasks: Sequence[str],
    *,
    max_workers: int = DEFAULT_GRADLE_WORKERS,
    use_nice: bool = True,
) -> list[str]:
    """Build a resource-bounded Gradle command matching repository limits."""
    cmd: list[str] = []
    if use_nice:
        nice_bin = shutil.which("nice")
        if nice_bin:
            cmd.extend([nice_bin, "-n", "10"])
        ionice_bin = shutil.which("ionice")
        if ionice_bin:
            cmd.extend([ionice_bin, "-c", "2", "-n", "7"])

    cmd.extend(
        [
            str(repo_dir / "gradlew"),
            "--no-daemon",
            f"--max-workers={max_workers}",
            f"-Dorg.gradle.jvmargs={DEFAULT_GRADLE_JVMARGS}",
            "-Dkotlin.compiler.execution.strategy=in-process",
            f"-Djava.io.tmpdir={tmpdir}",
            *tasks,
        ]
    )
    return cmd


def build_gradle_env(
    config: WorkstationConfig,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build a clean Gradle environment reusing workstation caches without modifying global configs."""
    env = dict(os.environ if base_env is None else base_env)
    for key in SCRUBBED_ENV_KEYS:
        env.pop(key, None)
    # Never allow compiler cache variables into Gradle or native sub-tools.
    for key in list(env):
        if key == "CCACHE_DIR" or key.startswith("CCACHE_"):
            env.pop(key, None)

    env["TMPDIR"] = str(config.tmpdir)
    env["GRADLE_USER_HOME"] = str(config.gradle_user_home)
    env["GRADLE_OPTS"] = f"{DEFAULT_GRADLE_JVMARGS} -Djava.io.tmpdir={config.tmpdir}"
    env["LC_ALL"] = "C"
    if config.android_sdk_root is not None:
        env["ANDROID_SDK_ROOT"] = str(config.android_sdk_root)
        env["ANDROID_HOME"] = str(config.android_sdk_root)
    if config.java_home is not None:
        env["JAVA_HOME"] = str(config.java_home)
        env["PATH"] = f"{config.java_home / 'bin'}:{env.get('PATH', '')}"
    return env


def verify_apk_signature(
    apksigner: Path,
    apk_path: Path,
    env: Mapping[str, str] | None = None,
) -> tuple[bool, str]:
    """Run apksigner verify --verbose and require both exit code 0 and 'Verifies'."""
    proc = subprocess.run(
        [str(apksigner), "verify", "--verbose", str(apk_path)],
        env=dict(env) if env is not None else None,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    output = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
    ok = proc.returncode == 0 and bool(APKSIGNER_OK_RE.search(output))
    return ok, output.strip()


def sha256_file(path: Path) -> str:
    """Compute SHA-256 hex digest of a file in streaming chunks."""
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def _save_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(path.suffix + ".part")
    part.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(part, path)


def _ensure_state_permissions(state_dir: Path) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(state_dir, 0o700)


def stage_verified_apk(
    *,
    apk_src: Path,
    out_dir: Path,
    upstream_sha: str,
    synthesized_sha: str,
    fingerprint: str,
    plugin_shas: dict[str, str],
    build_mode: str = DEFAULT_BUILD_MODE,
    built_at: int | None = None,
) -> dict:
    """Atomically copy a verified APK into persistent artifact storage with SHA-256 metadata."""
    if not apk_src.is_file() or apk_src.is_symlink():
        raise FileNotFoundError(f"Verified APK not found as regular file: {apk_src}")

    ts = int(time.time()) if built_at is None else int(built_at)
    stamp = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y%m%d")
    filename = f"kdeconnect-continuity-{stamp}-{upstream_sha[:12]}-{synthesized_sha[:12]}-{build_mode}.apk"

    out_dir.mkdir(parents=True, exist_ok=True)
    dest_apk = out_dir / filename
    part_apk = out_dir / f".{filename}.part"
    shutil.copy2(apk_src, part_apk)
    digest = sha256_file(part_apk)
    size_bytes = part_apk.stat().st_size
    os.replace(part_apk, dest_apk)

    sha_file = out_dir / f"{filename}.sha256"
    part_sha = out_dir / f".{filename}.sha256.part"
    part_sha.write_text(f"{digest}  {filename}\n", encoding="utf-8")
    os.replace(part_sha, sha_file)

    record = {
        "filename": filename,
        "path": str(dest_apk),
        "sha256_path": str(sha_file),
        "sha256": digest,
        "bytes": size_bytes,
        "build_mode": build_mode,
        "upstream_sha": upstream_sha,
        "synthesized_sha": synthesized_sha,
        "fingerprint": fingerprint,
        "plugin_shas": dict(plugin_shas),
        "built_at": ts,
    }
    _save_json(out_dir / "latest.json", record)
    return record


def prune_old_android_artifacts(
    out_dir: Path,
    logs_dir: Path,
    *,
    keep: int = DEFAULT_KEEP_APKS,
    protected_filenames: set[str] | None = None,
) -> dict[str, list[str]]:
    """Prune superseded APKs and Android build logs while preserving latest verified artifacts."""
    keep = max(1, int(keep))
    protected: set[str] = set(protected_filenames or ())
    latest_path = out_dir / "latest.json"
    if latest_path.is_file():
        try:
            meta = json.loads(latest_path.read_text(encoding="utf-8"))
            fname = meta.get("filename")
            if isinstance(fname, str) and fname:
                protected.add(fname)
        except json.JSONDecodeError:
            pass

    removed_apks: list[str] = []
    if out_dir.is_dir():
        apk_files = sorted(
            (p for p in out_dir.glob("*.apk") if p.is_file() and not p.is_symlink()),
            key=lambda p: (p.stat().st_mtime, p.name),
            reverse=True,
        )
        for idx, apk in enumerate(apk_files):
            if idx < keep or apk.name in protected:
                continue
            apk.unlink(missing_ok=True)
            (out_dir / f"{apk.name}.sha256").unlink(missing_ok=True)
            removed_apks.append(apk.name)

    removed_logs: list[str] = []
    if logs_dir.is_dir():
        log_files = sorted(
            (p for p in logs_dir.glob("android-build-*.log") if p.is_file() and not p.is_symlink()),
            key=lambda p: (p.stat().st_mtime, p.name),
            reverse=True,
        )
        for idx, log_file in enumerate(log_files):
            if idx < keep:
                continue
            log_file.unlink(missing_ok=True)
            removed_logs.append(log_file.name)

    return {"removed_apks": removed_apks, "removed_logs": removed_logs}


def clean_builder_transient_dirs(builder_repo_dir: Path) -> list[str]:
    """Remove transient Gradle build directories inside the isolated builder mirror."""
    removed: list[str] = []
    for name in ("build", ".kotlin"):
        target = builder_repo_dir / name
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target, ignore_errors=True)
            removed.append(name)
    return removed


def verify_staged_apk_integrity(apk_path: Path, expected_sha256: str | None = None) -> list[str]:
    """Verify that a staged APK is a regular file matching an expected SHA-256 digest."""
    issues: list[str] = []
    if apk_path.is_symlink():
        return [f"Refusing symlink APK path: {apk_path}"]
    if not apk_path.is_file():
        return [f"APK file not found: {apk_path}"]
    if expected_sha256 is not None:
        if not SHA256_RE.match(expected_sha256):
            issues.append(f"Invalid expected SHA-256 format: {expected_sha256!r}")
            return issues
        actual = sha256_file(apk_path)
        if actual.lower() != expected_sha256.lower():
            issues.append(f"APK SHA-256 mismatch: got {actual}, expected {expected_sha256}")
    return issues


def parse_adb_devices(output: str) -> list[dict[str, str]]:
    """Parse 'adb devices -l' output into structured device records."""
    devices: list[dict[str, str]] = []
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("List of devices") or line.startswith("* "):
            continue
        parts = line.split(None, 2)
        if len(parts) < 2:
            continue
        devices.append(
            {
                "serial": parts[0],
                "state": parts[1],
                "details": parts[2] if len(parts) > 2 else "",
            }
        )
    return devices


def select_adb_target(
    devices: list[dict[str, str]],
    requested_serial: str | None = None,
) -> tuple[str | None, str]:
    """Select an unambiguous online ADB target device or return a clear error."""
    if requested_serial:
        for dev in devices:
            if dev["serial"] == requested_serial:
                if dev["state"] == "device":
                    return requested_serial, ""
                return None, f"ADB device '{requested_serial}' is in state '{dev['state']}', expected 'device'"
        return None, f"ADB device '{requested_serial}' not found; check USB cable or Wi-Fi adb connection"

    online = [dev for dev in devices if dev["state"] == "device"]
    if len(online) == 1:
        return online[0]["serial"], ""
    if not online:
        return None, "No online ADB devices found; connect phone via USB or Wi-Fi adb"
    serials = ", ".join(dev["serial"] for dev in online)
    return None, f"Multiple ADB devices connected ({serials}); specify --serial <id>"


def _send_desktop_notification(title: str, body: str, urgency: str = "normal", enabled: bool = True) -> None:
    if not enabled:
        return
    if not any(os.environ.get(var) for var in ("DISPLAY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS")):
        return
    notify_bin = shutil.which("notify-send")
    if not notify_bin:
        return
    try:
        subprocess.run(
            [notify_bin, "-a", "KDE Connect Builder", "-u", urgency, title, body],
            check=False,
            capture_output=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def _read_plugin_heads(android_src: Path, active_plugins: Sequence) -> tuple[dict[str, str], list[tuple[str, str]]]:
    """Read active Android plugin branch SHAs strictly read-only from KDECONNECT_ANDROID_SRC."""
    plugin_shas: dict[str, str] = {}
    branch_pairs: list[tuple[str, str]] = []
    for item in active_plugins:
        branch = item.android_branch
        ref = f"refs/heads/{branch}"
        proc = run_git_hardened(
            android_src,
            "rev-parse",
            "--verify",
            ref,
            allow_file_protocol=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"Missing active Android branch '{branch}' for plugin '{item.id}' in {android_src}")
        sha = proc.stdout.strip()
        if not SHA40_RE.match(sha):
            raise RuntimeError(f"Invalid commit SHA for {branch}: {sha!r}")
        plugin_shas[item.id] = sha
        branch_pairs.append((item.id, branch))
    return plugin_shas, branch_pairs


def _sync_isolated_builder_repo(
    *,
    builder_repo: Path,
    android_src: Path,
    upstream_url: str,
    branch_pairs: Sequence[tuple[str, str]],
    allow_local_test: bool = False,
) -> tuple[str, list[PluginStackEntry]]:
    """Sync isolated builder mirror from upstream and read-only local plugin branches."""
    validated_url = validate_remote_url(upstream_url, allow_local_test=allow_local_test)
    builder_repo.parent.mkdir(parents=True, exist_ok=True)

    if not (builder_repo / ".git").exists():
        run_git_hardened(None, "init", "-q", "-b", "master", str(builder_repo))
        run_git_hardened(builder_repo, "remote", "add", "origin", validated_url)
        # Seed objects from local checkout first to avoid downloading full history.
        seed_check = run_git_hardened(
            android_src,
            "rev-parse",
            "--verify",
            "refs/remotes/origin/master",
            allow_file_protocol=True,
            check=False,
        )
        if seed_check.returncode == 0:
            run_git_hardened(
                builder_repo,
                "fetch",
                str(android_src),
                "+refs/remotes/origin/master:refs/remotes/origin/master",
                allow_file_protocol=True,
            )
    else:
        cur_url = run_git_hardened(builder_repo, "remote", "get-url", "origin").stdout.strip()
        validate_remote_url(cur_url, allow_local_test=allow_local_test)
        if cur_url != validated_url:
            run_git_hardened(builder_repo, "remote", "set-url", "origin", validated_url)

    run_git_hardened(
        builder_repo,
        "fetch",
        "origin",
        "+refs/heads/master:refs/remotes/origin/master",
        allow_file_protocol=allow_local_test,
    )
    upstream_sha = run_git_hardened(builder_repo, "rev-parse", "refs/remotes/origin/master").stdout.strip()

    fetch_specs = [f"+refs/heads/{branch}:refs/heads/plugin/{pid}" for pid, branch in branch_pairs]
    run_git_hardened(
        builder_repo,
        "fetch",
        str(android_src),
        *fetch_specs,
        allow_file_protocol=True,
    )

    stack_entries: list[PluginStackEntry] = []
    for pid, branch in branch_pairs:
        plugin_ref = f"refs/heads/plugin/{pid}"
        mb_proc = run_git_hardened(
            builder_repo,
            "merge-base",
            plugin_ref,
            upstream_sha,
            check=False,
        )
        if mb_proc.returncode != 0:
            raise RuntimeError(f"Unable to compute merge-base for {branch}: {mb_proc.stderr.strip()}")
        merge_base = mb_proc.stdout.strip()
        issues = check_upstream_branch(builder_repo, merge_base, head_ref=plugin_ref)
        if issues:
            raise RuntimeError(f"Compliance failed for {pid} ({branch}): {'; '.join(issues)}")
        stack_entries.append(
            PluginStackEntry(
                plugin_id=pid,
                plugin_ref=plugin_ref,
                plugin_base_sha=merge_base,
            )
        )

    return upstream_sha, stack_entries


def run_build_cycle(
    config: WorkstationConfig,
    *,
    upstream_url: str = ANDROID_UPSTREAM_URL,
    dry_run: bool = False,
    force: bool = False,
    skip_tests: bool = False,
    keep: int = DEFAULT_KEEP_APKS,
    notify: bool = True,
    use_nice: bool = True,
    check_non_tmpfs: bool = True,
    allow_local_test: bool = False,
    apk_rel_path: Path = DEFAULT_APK_REL_PATH,
) -> int:
    """Check upstream drift, synthesize stack in isolated mirror, build/verify APK, and stage."""
    env_check = verify_workstation_environment(config, require_adb=False, check_non_tmpfs=check_non_tmpfs)
    if not env_check.ok:
        for err in env_check.errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1

    assert config.android_src is not None
    apksigner = Path(env_check.details["apksigner"])
    _ensure_state_permissions(config.state_dir)

    try:
        active_plugins = active_android_plugins(load_registry(config.registry_path))
        if not active_plugins:
            print("ERROR: No active Android plugins configured in plugins.toml", file=sys.stderr)
            return 1
        plugin_shas, branch_pairs = _read_plugin_heads(config.android_src, active_plugins)
        upstream_sha = query_remote_head(
            upstream_url,
            "refs/heads/master",
            allow_local_test=allow_local_test,
        )
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        print(f"ERROR: Failed to inspect Android upstream or branches: {exc}", file=sys.stderr)
        return 1

    mode_salt = f"{DEFAULT_BUILD_MODE}:tests={'off' if skip_tests else 'on'}"
    fingerprint = compute_stack_fingerprint(upstream_sha, plugin_shas, mode_salt)

    sync_path = config.state_dir / "sync" / "android_build.json"
    sync_state = json.loads(sync_path.read_text(encoding="utf-8")) if sync_path.is_file() else {}

    built_apk_raw = sync_state.get("built_apk_path")
    built_sha = sync_state.get("built_apk_sha256")
    apk_still_valid = (
        isinstance(built_apk_raw, str)
        and bool(built_apk_raw)
        and isinstance(built_sha, str)
        and not verify_staged_apk_integrity(Path(built_apk_raw), built_sha)
    )

    if not force and sync_state.get("built_fingerprint") == fingerprint and apk_still_valid:
        prefix = "[dry-run] " if dry_run else ""
        print(f"{prefix}Up to date (fingerprint={fingerprint[:12]}, upstream={upstream_sha[:12]}, apk={built_apk_raw})")
        return 0

    cand = sync_state.get("active_candidate")
    if (
        not force
        and isinstance(cand, dict)
        and cand.get("fingerprint") == fingerprint
        and str(cand.get("stage", "")) in ("failed_gate", "rebase_conflict")
    ):
        prefix = "[dry-run] " if dry_run else ""
        print(
            f"{prefix}Circuit breaker: skipping previously failed fingerprint "
            f"{fingerprint[:12]} (stage={cand.get('stage')}, status={cand.get('status')})"
        )
        return 0

    if dry_run:
        print(
            f"[dry-run] Would synthesize and build Android APK for "
            f"fingerprint={fingerprint[:12]} upstream={upstream_sha[:12]} "
            f"plugins={','.join(sorted(plugin_shas))}"
        )
        return 0

    logs_dir = config.state_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)

    try:
        fetched_sha, stack_entries = _sync_isolated_builder_repo(
            builder_repo=config.builder_repo_dir,
            android_src=config.android_src,
            upstream_url=upstream_url,
            branch_pairs=branch_pairs,
            allow_local_test=allow_local_test,
        )
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        sync_state["active_candidate"] = {
            "fingerprint": fingerprint,
            "stage": "failed_gate",
            "status": "sync_or_compliance_failed",
            "error": str(exc),
            "updated_at": int(time.time()),
        }
        _save_json(sync_path, sync_state)
        print(f"ERROR: Builder sync failed: {exc}", file=sys.stderr)
        _send_desktop_notification(
            "KDE Connect APK rebuild failed",
            f"Sync or compliance check failed ({upstream_sha[:12]}).",
            urgency="critical",
            enabled=notify,
        )
        return 1

    if fetched_sha != upstream_sha:
        upstream_sha = fetched_sha
        fingerprint = compute_stack_fingerprint(upstream_sha, plugin_shas, mode_salt)

    synth = synthesize_plugin_stack(
        repo_dir=config.builder_repo_dir,
        upstream_ref="refs/remotes/origin/master",
        entries=stack_entries,
        target_branch="work/continuity-stack",
        allow_file_protocol=False,
    )
    if not synth.ok or not synth.synthesized_sha:
        stage = "rebase_conflict" if synth.status == "rebase_conflict" else "failed_gate"
        sync_state["active_candidate"] = {
            "fingerprint": fingerprint,
            "upstream_sha": upstream_sha,
            "plugin_shas": dict(plugin_shas),
            "stage": stage,
            "status": synth.status,
            "conflict_files": list(synth.conflict_files),
            "error": synth.error,
            "updated_at": int(time.time()),
        }
        _save_json(sync_path, sync_state)
        print(f"ERROR: Android stack synthesis failed ({synth.status}): {synth.error}", file=sys.stderr)
        _send_desktop_notification(
            "KDE Connect APK rebuild conflict",
            f"Stack synthesis failed ({synth.status}) on {upstream_sha[:12]}.",
            urgency="critical",
            enabled=notify,
        )
        return 1

    stack_issues = check_upstream_branch(
        config.builder_repo_dir,
        "refs/remotes/origin/master",
        head_ref="work/continuity-stack",
    )
    if stack_issues:
        sync_state["active_candidate"] = {
            "fingerprint": fingerprint,
            "upstream_sha": upstream_sha,
            "synthesized_sha": synth.synthesized_sha,
            "stage": "failed_gate",
            "status": "stack_compliance_failed",
            "error": "; ".join(stack_issues),
            "updated_at": int(time.time()),
        }
        _save_json(sync_path, sync_state)
        print(f"ERROR: Synthesized stack compliance failed: {stack_issues}", file=sys.stderr)
        return 1

    gradlew = config.builder_repo_dir / "gradlew"
    if not gradlew.is_file() or not os.access(gradlew, os.X_OK):
        sync_state["active_candidate"] = {
            "fingerprint": fingerprint,
            "stage": "failed_gate",
            "status": "missing_gradlew",
            "error": f"Executable gradlew not found: {gradlew}",
            "updated_at": int(time.time()),
        }
        _save_json(sync_path, sync_state)
        print(f"ERROR: Executable gradlew not found: {gradlew}", file=sys.stderr)
        return 1

    tasks = ["assembleDebug"] if skip_tests else ["assembleDebug", "lintDebug", "testDebugUnitTest"]
    gradle_cmd = build_gradle_command(
        config.builder_repo_dir,
        config.tmpdir,
        tasks,
        max_workers=DEFAULT_GRADLE_WORKERS,
        use_nice=use_nice,
    )
    gradle_env = build_gradle_env(config)
    log_path = logs_dir / f"android-build-{fingerprint[:12]}.log"

    print(
        f"Building Android APK (upstream={upstream_sha[:12]}, stack={synth.synthesized_sha[:12]}, "
        f"tasks={' '.join(tasks)})...",
        flush=True,
    )
    try:
        with log_path.open("w", encoding="utf-8") as log_fh:
            proc = subprocess.run(
                gradle_cmd,
                cwd=config.builder_repo_dir,
                env=gradle_env,
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                check=False,
            )
        if proc.returncode != 0:
            sync_state["active_candidate"] = {
                "fingerprint": fingerprint,
                "upstream_sha": upstream_sha,
                "synthesized_sha": synth.synthesized_sha,
                "stage": "failed_gate",
                "status": "gradle_failed",
                "returncode": proc.returncode,
                "log_path": str(log_path),
                "updated_at": int(time.time()),
            }
            _save_json(sync_path, sync_state)
            print(f"ERROR: Gradle build failed (rc={proc.returncode}); see {log_path}", file=sys.stderr)
            _send_desktop_notification(
                "KDE Connect APK rebuild failed",
                f"Gradle exited with {proc.returncode}; inspect {log_path.name}.",
                urgency="critical",
                enabled=notify,
            )
            return 1

        apk_src = config.builder_repo_dir / apk_rel_path
        if not apk_src.is_file():
            sync_state["active_candidate"] = {
                "fingerprint": fingerprint,
                "upstream_sha": upstream_sha,
                "synthesized_sha": synth.synthesized_sha,
                "stage": "failed_gate",
                "status": "missing_apk_output",
                "error": f"Expected APK missing: {apk_src}",
                "log_path": str(log_path),
                "updated_at": int(time.time()),
            }
            _save_json(sync_path, sync_state)
            print(f"ERROR: Expected APK not found after Gradle build: {apk_src}", file=sys.stderr)
            return 1

        sig_ok, sig_out = verify_apk_signature(apksigner, apk_src, env=gradle_env)
        with log_path.open("a", encoding="utf-8") as log_fh:
            log_fh.write("\n--- apksigner verify ---\n")
            log_fh.write(sig_out + "\n")
        if not sig_ok:
            sync_state["active_candidate"] = {
                "fingerprint": fingerprint,
                "upstream_sha": upstream_sha,
                "synthesized_sha": synth.synthesized_sha,
                "stage": "failed_gate",
                "status": "apksigner_failed",
                "log_path": str(log_path),
                "updated_at": int(time.time()),
            }
            _save_json(sync_path, sync_state)
            print(f"ERROR: apksigner verification failed for {apk_src}; see {log_path}", file=sys.stderr)
            _send_desktop_notification(
                "KDE Connect APK verification failed",
                f"apksigner rejected APK on {upstream_sha[:12]}.",
                urgency="critical",
                enabled=notify,
            )
            return 1

        staged = stage_verified_apk(
            apk_src=apk_src,
            out_dir=config.apk_out_dir,
            upstream_sha=upstream_sha,
            synthesized_sha=synth.synthesized_sha,
            fingerprint=fingerprint,
            plugin_shas=plugin_shas,
        )
    finally:
        clean_builder_transient_dirs(config.builder_repo_dir)

    pruned = prune_old_android_artifacts(
        config.apk_out_dir,
        logs_dir,
        keep=keep,
        protected_filenames={staged["filename"]},
    )

    sync_state["built_fingerprint"] = fingerprint
    sync_state["built_upstream_sha"] = upstream_sha
    sync_state["built_synthesized_sha"] = synth.synthesized_sha
    sync_state["built_plugin_shas"] = dict(plugin_shas)
    sync_state["built_apk_path"] = staged["path"]
    sync_state["built_apk_sha256"] = staged["sha256"]
    sync_state["built_at"] = staged["built_at"]
    sync_state["build_log"] = str(log_path)
    sync_state["active_candidate"] = {
        "fingerprint": fingerprint,
        "upstream_sha": upstream_sha,
        "synthesized_sha": synth.synthesized_sha,
        "stage": "built",
        "status": "ok",
        "apk_path": staged["path"],
        "apk_sha256": staged["sha256"],
        "log_path": str(log_path),
        "updated_at": staged["built_at"],
    }
    _save_json(sync_path, sync_state)

    summary = {
        **staged,
        "log_path": str(log_path),
        "pruned": pruned,
    }
    print(json.dumps(summary, indent=2, sort_keys=True))
    _send_desktop_notification(
        "KDE Connect APK rebuilt",
        f"Ready for manual ADB install: {staged['filename']} (upstream {upstream_sha[:12]})",
        urgency="normal",
        enabled=notify,
    )
    return 0


def run_manual_install(
    config: WorkstationConfig,
    *,
    serial: str | None = None,
    connect: bool = False,
    apk_override: Path | None = None,
    dry_run: bool = False,
) -> int:
    """Manually install the latest verified (or explicit) APK to Android User 0 via USB or Wi-Fi ADB."""
    adb = find_adb(config.android_sdk_root)
    if adb is None:
        print("ERROR: adb executable not found in ANDROID_SDK_ROOT/platform-tools or PATH", file=sys.stderr)
        return 1

    expected_sha256: str | None = None
    if apk_override is not None:
        apk_path = apk_override.expanduser().resolve()
    else:
        latest_path = config.apk_out_dir / "latest.json"
        if not latest_path.is_file():
            print(f"ERROR: No staged APK metadata found at {latest_path}; run 'cycle' first", file=sys.stderr)
            return 1
        meta = json.loads(latest_path.read_text(encoding="utf-8"))
        apk_path = Path(str(meta.get("path", "")))
        raw_sha = meta.get("sha256")
        expected_sha256 = str(raw_sha) if isinstance(raw_sha, str) else None

    issues = verify_staged_apk_integrity(apk_path, expected_sha256)
    if issues:
        for item in issues:
            print(f"ERROR: {item}", file=sys.stderr)
        return 1

    if connect:
        if not serial or ":" not in serial:
            print("ERROR: --connect requires --serial <host:port> for Wi-Fi ADB", file=sys.stderr)
            return 1
        if dry_run:
            print(f"[dry-run] Would run: {adb} connect {serial}")
        else:
            conn_proc = subprocess.run([str(adb), "connect", serial], capture_output=True, text=True, check=False)
            conn_msg = (conn_proc.stdout or conn_proc.stderr or "").strip()
            lower_msg = conn_msg.lower()
            if conn_proc.returncode != 0 or any(
                bad in lower_msg for bad in ("failed to connect", "cannot connect", "unable to connect")
            ):
                print(
                    f"ERROR: adb connect {serial} failed: {conn_msg}",
                    file=sys.stderr,
                )
                return 1

    if dry_run and connect and serial:
        target_serial = serial
    else:
        dev_proc = subprocess.run([str(adb), "devices", "-l"], capture_output=True, text=True, check=False)
        if dev_proc.returncode != 0:
            print(f"ERROR: adb devices failed: {dev_proc.stderr.strip()}", file=sys.stderr)
            return 1
        devices = parse_adb_devices(dev_proc.stdout)
        target_serial, err = select_adb_target(devices, requested_serial=serial)
        if not target_serial:
            print(f"ERROR: {err}", file=sys.stderr)
            return 1

    install_cmd = [str(adb), "-s", target_serial, "install", "-r", "--user", "0", str(apk_path)]
    if dry_run:
        print(f"[dry-run] Would run: {' '.join(install_cmd)}")
        return 0

    proc = subprocess.run(install_cmd, capture_output=True, text=True, check=False)
    if proc.stdout:
        print(proc.stdout.strip())
    if proc.returncode != 0:
        if proc.stderr:
            print(proc.stderr.strip(), file=sys.stderr)
        return proc.returncode
    print(f"Installed {apk_path.name} onto {target_serial} (User 0)")
    return 0


def _cmd_status(config: WorkstationConfig, check_remote: bool) -> int:
    sync_path = config.state_dir / "sync" / "android_build.json"
    latest_path = config.apk_out_dir / "latest.json"
    payload: dict[str, object] = {
        "apk_out_dir": str(config.apk_out_dir),
        "builder_repo_dir": str(config.builder_repo_dir),
        "sync_state": json.loads(sync_path.read_text(encoding="utf-8")) if sync_path.is_file() else None,
        "latest_apk": json.loads(latest_path.read_text(encoding="utf-8")) if latest_path.is_file() else None,
    }
    latest = payload["latest_apk"]
    if isinstance(latest, dict) and isinstance(latest.get("path"), str):
        sha = latest.get("sha256") if isinstance(latest.get("sha256"), str) else None
        issues = verify_staged_apk_integrity(Path(latest["path"]), sha)
        payload["latest_apk_valid"] = not issues
        if issues:
            payload["latest_apk_issues"] = issues

    if check_remote:
        try:
            remote_sha = query_remote_head(ANDROID_UPSTREAM_URL, "refs/heads/master")
            built_sha = (
                payload["sync_state"].get("built_upstream_sha")
                if isinstance(payload["sync_state"], dict)
                else None
            )
            payload["remote_upstream_master_sha"] = remote_sha
            payload["upstream_drift"] = bool(built_sha != remote_sha)
        except Exception as exc:
            payload["remote_check_error"] = str(exc)

    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0


def _cmd_cleanup(config: WorkstationConfig, keep: int) -> int:
    _ensure_state_permissions(config.state_dir)
    pruned = prune_old_android_artifacts(config.apk_out_dir, config.state_dir / "logs", keep=keep)
    removed_builder = clean_builder_transient_dirs(config.builder_repo_dir)
    git_gc_ran = False
    if (config.builder_repo_dir / ".git" / "HEAD").is_file():
        run_git_hardened(config.builder_repo_dir, "gc", "--auto", check=False)
        git_gc_ran = True
    print(
        json.dumps(
            {**pruned, "removed_builder_dirs": removed_builder, "git_gc_ran": git_gc_ran},
            indent=2,
            sort_keys=True,
        )
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Workstation Android APK auto-rebuild controller")
    parser.add_argument("--registry", type=Path, default=None, help="Path to plugins.toml")
    parser.add_argument("--android-src", type=Path, default=None, help="Override KDECONNECT_ANDROID_SRC")
    parser.add_argument("--sdk-root", type=Path, default=None, help="Override ANDROID_SDK_ROOT")
    parser.add_argument("--tmpdir", type=Path, default=None, help="Override disk-backed TMPDIR")
    parser.add_argument("--apk-out-dir", type=Path, default=None, help="Override staged APK directory")

    sub = parser.add_subparsers(dest="command", required=True)

    ver_p = sub.add_parser("verify-env", help="Verify workstation SDK, JDK, apksigner, checkout, and TMPDIR")
    ver_p.add_argument("--require-adb", action="store_true")

    cycle_p = sub.add_parser("cycle", help="Check drift, synthesize stack, build/verify APK, and stage locally")
    cycle_p.add_argument("--dry-run", action="store_true")
    cycle_p.add_argument("--force", action="store_true", help="Rebuild even if fingerprint matches or circuit-broken")
    cycle_p.add_argument("--skip-tests", action="store_true", help="Run assembleDebug only without lint/unit tests")
    cycle_p.add_argument("--keep", type=int, default=DEFAULT_KEEP_APKS, help="Verified APKs to retain (default: 1)")
    cycle_p.add_argument("--no-notify", action="store_true", help="Disable desktop notifications")

    status_p = sub.add_parser("status", help="Show staged APK status and optional remote upstream drift")
    status_p.add_argument("--check-remote", action="store_true", help="Query kdeconnect-android origin/master HEAD")

    install_p = sub.add_parser("install", help="Manually install latest verified APK to User 0 via USB or Wi-Fi ADB")
    install_p.add_argument("--serial", default=None, help="Target ADB serial or Wi-Fi host:port")
    install_p.add_argument("--connect", action="store_true", help="Run 'adb connect <serial>' before installing")
    install_p.add_argument("--apk", type=Path, default=None, help="Explicit APK path instead of latest.json")
    install_p.add_argument("--dry-run", action="store_true", help="Verify APK and target selection without installing")

    cleanup_p = sub.add_parser("cleanup", help="Prune superseded APKs, build logs, and transient builder dirs")
    cleanup_p.add_argument("--keep", type=int, default=DEFAULT_KEEP_APKS)

    args = parser.parse_args()
    config = resolve_workstation_config(
        root=ROOT,
        state_dir=STATE,
        registry_path=args.registry,
        android_src_override=args.android_src,
        sdk_override=args.sdk_root,
        tmpdir_override=args.tmpdir,
        apk_out_override=args.apk_out_dir,
    )

    if args.command == "verify-env":
        result = verify_workstation_environment(config, require_adb=args.require_adb)
        if not result.ok:
            for err in result.errors:
                print(f"ERROR: {err}", file=sys.stderr)
            return 1
        print(json.dumps({"ok": True, **result.details}, indent=2, sort_keys=True))
        return 0

    if args.command == "cycle":
        return run_build_cycle(
            config,
            dry_run=args.dry_run,
            force=args.force,
            skip_tests=args.skip_tests,
            keep=args.keep,
            notify=not args.no_notify,
        )

    if args.command == "status":
        return _cmd_status(config, check_remote=args.check_remote)

    if args.command == "install":
        return run_manual_install(
            config,
            serial=args.serial,
            connect=args.connect,
            apk_override=args.apk,
            dry_run=args.dry_run,
        )

    if args.command == "cleanup":
        return _cmd_cleanup(config, keep=args.keep)

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
