#!/bin/bash
# SPDX-FileCopyrightText: 2026 Dmitriy Volkov <dennshield@duck.com>
# SPDX-License-Identifier: GPL-2.0-only OR GPL-3.0-only OR LicenseRef-KDE-Accepted-GPL

set -euo pipefail
umask 077

project=$(cd "$(dirname "$0")/.." && pwd -P)
mkdir -p "$project/.state"
exec 9>"$project/.state/android-builder.lock"
flock -n 9 || exit 0

caller_tmpdir=${TMPDIR:-}
if [[ -r "$project/.state/local.env" ]]; then
    set -a
    # shellcheck source=/dev/null
    source "$project/.state/local.env"
    set +a
fi
host_local_env="${XDG_CONFIG_HOME:-$HOME/.config}/kdeconnect-plugins/local.env"
if [[ -r "$host_local_env" ]]; then
    set -a
    # shellcheck source=/dev/null
    source "$host_local_env"
    set +a
fi

export TMPDIR="${caller_tmpdir:-${TMPDIR:-$project/.state/tmp}}"
mkdir -p "$TMPDIR"
if command -v findmnt >/dev/null 2>&1; then
    if [[ $(findmnt -n -o FSTYPE -T "$TMPDIR") == tmpfs ]]; then
        echo "Refusing tmpfs TMPDIR: $TMPDIR" >&2
        exit 1
    fi
fi

log="$project/.state/android-builder.log"
if [[ -f $log && $(stat -c %s "$log") -gt 2097152 ]]; then
    mv -f -- "$log" "$log.previous"
fi

export PYTHONUNBUFFERED=1
cd "$project"

if [[ $# -eq 0 ]]; then
    set -- cycle
fi

python3 "$project/tools/android_controller.py" "$@" 2>&1 | tee -a "$log"
