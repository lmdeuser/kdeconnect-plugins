#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Dmitriy Volkov <dennshield@duck.com>
# SPDX-License-Identifier: GPL-2.0-only OR GPL-3.0-only OR LicenseRef-KDE-Accepted-GPL

"""Install or remove the managed workstation systemd --user timer for Android APK auto-rebuild."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import subprocess
import sys

MARKER = "# Managed by tools/install_android_timer.py"
SERVICE_NAME = "kdeconnect-android-rebuild.service"
TIMER_NAME = "kdeconnect-android-rebuild.timer"
DEFAULT_CALENDAR = "*-*-* 00/6:20:00"
CALENDAR_SAFE_RE = re.compile(r"^[A-Za-z0-9*:,./~ -]+$")


def validate_calendar(calendar: str) -> str:
    """Validate a systemd OnCalendar specification against newline or directive injection."""
    cleaned = calendar.strip()
    if not cleaned or not CALENDAR_SAFE_RE.match(cleaned):
        raise ValueError(f"Invalid OnCalendar expression: {calendar!r}")
    return cleaned


def _quote_systemd_path(path: Path) -> str:
    escaped = str(path).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return f'"{escaped}"'


def render_service_unit(project_root: Path) -> str:
    """Render the oneshot systemd --user service unit for workstation APK rebuilds."""
    root = project_root.resolve()
    runner = root / "tools" / "run-android-builder.sh"
    return (
        f"{MARKER}\n"
        "[Unit]\n"
        "Description=KDE Connect Android Continuity APK Auto-Rebuild\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"WorkingDirectory={_quote_systemd_path(root)}\n"
        f"ExecStart={_quote_systemd_path(runner)} cycle\n"
        "Nice=10\n"
        "IOSchedulingClass=best-effort\n"
        "IOSchedulingPriority=7\n"
        "TimeoutStartSec=45m\n"
    )


def render_timer_unit(calendar: str = DEFAULT_CALENDAR) -> str:
    """Render the persistent systemd --user timer unit for workstation APK rebuilds."""
    validated = validate_calendar(calendar)
    return (
        f"{MARKER}\n"
        "[Unit]\n"
        "Description=Periodic KDE Connect Android Continuity APK Auto-Rebuild\n"
        "\n"
        "[Timer]\n"
        f"OnCalendar={validated}\n"
        "RandomizedDelaySec=10m\n"
        "Persistent=true\n"
        f"Unit={SERVICE_NAME}\n"
        "\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )


def default_unit_dir() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".config")
    return base / "systemd" / "user"


def _ensure_managed_or_absent(path: Path) -> None:
    if not path.exists():
        return
    if path.is_symlink():
        raise ValueError(f"Refusing symlink unit path: {path}")
    first_line = path.read_text(encoding="utf-8").splitlines()[:1]
    if not first_line or first_line[0] != MARKER:
        raise ValueError(f"Refusing to modify unmanaged unit file: {path}")


def install_units(
    project_root: Path,
    unit_dir: Path,
    *,
    calendar: str = DEFAULT_CALENDAR,
    dry_run: bool = False,
    run_systemctl: bool = True,
) -> tuple[str, str]:
    """Write managed service and timer units and optionally enable the timer via systemctl --user."""
    service_text = render_service_unit(project_root)
    timer_text = render_timer_unit(calendar)
    service_path = unit_dir / SERVICE_NAME
    timer_path = unit_dir / TIMER_NAME

    if dry_run:
        return service_text, timer_text

    unit_dir.mkdir(parents=True, exist_ok=True)
    _ensure_managed_or_absent(service_path)
    _ensure_managed_or_absent(timer_path)

    for path, content in ((service_path, service_text), (timer_path, timer_text)):
        part = path.with_suffix(path.suffix + ".part")
        part.write_text(content, encoding="utf-8")
        os.replace(part, path)

    if run_systemctl:
        env = {**os.environ, "LC_ALL": "C"}
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True, env=env)
        subprocess.run(["systemctl", "--user", "enable", "--now", TIMER_NAME], check=True, env=env)

    return service_text, timer_text


def remove_units(
    unit_dir: Path,
    *,
    dry_run: bool = False,
    run_systemctl: bool = True,
) -> list[str]:
    """Disable and remove only the managed Android APK rebuild systemd --user units."""
    service_path = unit_dir / SERVICE_NAME
    timer_path = unit_dir / TIMER_NAME
    _ensure_managed_or_absent(service_path)
    _ensure_managed_or_absent(timer_path)

    removed: list[str] = []
    for path in (timer_path, service_path):
        if path.exists():
            removed.append(str(path))
            if not dry_run:
                if run_systemctl and path == timer_path:
                    env = {**os.environ, "LC_ALL": "C"}
                    subprocess.run(
                        ["systemctl", "--user", "disable", "--now", TIMER_NAME],
                        check=False,
                        env=env,
                    )
                path.unlink(missing_ok=True)

    if not dry_run and run_systemctl and removed:
        env = {**os.environ, "LC_ALL": "C"}
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False, env=env)

    return removed


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Install or remove the workstation systemd --user timer for Android APK auto-rebuilds"
    )
    parser.add_argument(
        "--calendar",
        default=DEFAULT_CALENDAR,
        help=f"systemd OnCalendar schedule (default: {DEFAULT_CALENDAR!r})",
    )
    parser.add_argument("--unit-dir", type=Path, default=None, help="Override systemd user unit directory")
    parser.add_argument("--remove", action="store_true", help="Disable and remove only the managed units")
    parser.add_argument("--dry-run", action="store_true", help="Print rendered units or removals without applying")
    parser.add_argument("--no-systemctl", action="store_true", help="Write/remove files without invoking systemctl")
    args = parser.parse_args()

    project_root = Path(__file__).resolve().parents[1]
    unit_dir = args.unit_dir.expanduser().resolve() if args.unit_dir else default_unit_dir()

    try:
        if args.remove:
            removed = remove_units(unit_dir, dry_run=args.dry_run, run_systemctl=not args.no_systemctl)
            if args.dry_run:
                print("Would remove:" if removed else "No managed units found.")
                for item in removed:
                    print(f"  - {item}")
                return 0
            print(f"Removed {len(removed)} managed unit file(s); unrelated user timers preserved.")
            return 0

        service_text, timer_text = install_units(
            project_root,
            unit_dir,
            calendar=args.calendar,
            dry_run=args.dry_run,
            run_systemctl=not args.no_systemctl,
        )
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if args.dry_run:
        print(f"--- {unit_dir / SERVICE_NAME} ---")
        print(service_text, end="")
        print(f"--- {unit_dir / TIMER_NAME} ---")
        print(timer_text, end="")
        return 0

    print(
        f"Installed {TIMER_NAME} (OnCalendar={args.calendar}) in {unit_dir}; "
        "inspect with 'systemctl --user list-timers kdeconnect-android-rebuild.timer'."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
