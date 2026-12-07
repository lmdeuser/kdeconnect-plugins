#!/bin/bash
# SPDX-FileCopyrightText: 2026 Dmitriy Volkov <dennshield@duck.com>
# SPDX-License-Identifier: GPL-2.0-only OR GPL-3.0-only OR LicenseRef-KDE-Accepted-GPL

set -euo pipefail
umask 077

project=$(cd "$(dirname "$0")/.." && pwd -P)
mkdir -p "$project/.state/sync" "$project/.state/tmp"
exec 9>"$project/.state/android-dispatch.lock"
flock -n 9 || exit 0

export TMPDIR="$project/.state/tmp"
if command -v findmnt >/dev/null 2>&1; then
    if [[ $(findmnt -n -o FSTYPE -T "$TMPDIR") == tmpfs ]]; then
        echo "Refusing tmpfs TMPDIR: $TMPDIR" >&2
        exit 1
    fi
fi

if [[ -r "$project/.state/controller.env" ]]; then
    set -a
    # shellcheck source=/dev/null
    source "$project/.state/controller.env"
    set +a
fi

dispatch_env=""
for candidate in \
    "${XDG_CONFIG_HOME:-$HOME/.config}/kdeconnect-plugins/dispatch.env" \
    "$HOME/.config/kdeconnect-plugins/dispatch.env"; do
    if [[ -r "$candidate" ]]; then
        dispatch_env="$candidate"
        break
    fi
done
if [[ -n "$dispatch_env" ]]; then
    set -a
    # shellcheck source=/dev/null
    source "$dispatch_env"
    set +a
else
    dispatch_env="$HOME/.config/kdeconnect-plugins/dispatch.env"
fi

force=0
while [[ $# -gt 0 ]]; do
    case "$1" in
        --force)
            force=1
            shift
            ;;
        *)
            echo "Unknown argument: $1" >&2
            exit 2
            ;;
    esac
done

builder_host=${ANDROID_BUILDER_SSH_HOST:-}
builder_repo=${ANDROID_BUILDER_REPO_DIR:-}
status_collector=${RUNNER_STATUS_COLLECTOR:-}

if [[ -z "$builder_host" || -z "$builder_repo" ]]; then
    echo "Missing ANDROID_BUILDER_SSH_HOST or ANDROID_BUILDER_REPO_DIR in $dispatch_env" >&2
    exit 1
fi

export PYTHONDONTWRITEBYTECODE=1
export PYTHONUNBUFFERED=1
cd "$project"

drift_json=$(python3 -B -c "import contextlib, json, sys, tools.obs_controller as oc
with contextlib.redirect_stdout(sys.stderr):
    data = oc.check_android_upstream_drift()
print(json.dumps(data))")
needs_rebuild=$(printf '%s' "$drift_json" | python3 -B -c "import json, sys; d=json.load(sys.stdin); print('1' if d.get('needs_local_rebuild') else '0')")

if [[ "$needs_rebuild" != "1" && "$force" -ne 1 ]]; then
    echo "Android APK up_to_date ($drift_json)"
    exit 0
fi

if ! ssh -o BatchMode=yes -o ConnectTimeout=5 -- "$builder_host" true >/dev/null 2>&1; then
    echo "Android builder '$builder_host' offline (deferred)"
    exit 0
fi

echo "Dispatching bounded Android APK rebuild on $builder_host..."
ssh -o BatchMode=yes -- "$builder_host" "$builder_repo/tools/run-android-builder.sh" cycle

built_sha=$(
    ssh -o BatchMode=yes -- "$builder_host" "cat '$builder_repo/.state/artifacts/android/latest.json'" \
    | python3 -B -c "import json, re, sys; d=json.load(sys.stdin); sha=str(d.get('upstream_sha') or '').strip(); assert re.fullmatch(r'[0-9a-f]{40}', sha), f'Invalid upstream_sha: {sha!r}'; print(sha)"
)

tmp_base=$(mktemp "$project/.state/sync/.android_base.XXXXXX")
printf '%s\n' "$built_sha" >"$tmp_base"
chmod 600 "$tmp_base"
mv -f -- "$tmp_base" "$project/.state/sync/android_base.txt"

python3 -B -c "import contextlib, json, sys, tools.obs_controller as oc
with contextlib.redirect_stdout(sys.stderr):
    data = oc.check_android_upstream_drift()
print(json.dumps(data))"

if [[ -n "$status_collector" && -r "$status_collector" ]]; then
    python3 -B "$status_collector" --write-reports >/dev/null
fi
