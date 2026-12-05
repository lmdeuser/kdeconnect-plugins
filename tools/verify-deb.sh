#!/bin/bash
# SPDX-FileCopyrightText: 2026 Dmitriy Volkov <dennshield@duck.com>
# SPDX-License-Identifier: GPL-2.0-only OR GPL-3.0-only OR LicenseRef-KDE-Accepted-GPL

set -euo pipefail
umask 077

if [[ $# -lt 2 || $# -gt 3 ]]; then
    echo "Usage: $0 <kdeconnect-debs-dir> <libei-debs-dir> [expected-version]" >&2
    exit 2
fi

project=$(cd "$(dirname "$0")/.." && pwd -P)
export TMPDIR="${TMPDIR:-$project/.state/tmp}"
mkdir -p "$TMPDIR"
if [[ $(findmnt -n -o FSTYPE -T "$TMPDIR") == tmpfs ]]; then
    echo "Refusing tmpfs TMPDIR: $TMPDIR" >&2
    exit 1
fi

unset OSC_CONFIG SSH_AUTH_SOCK SSH_AGENT_PID GIT_SSH_COMMAND

if [[ -z ${DOCKER_HOST:-} ]]; then
    runtime_dir="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
    if [[ -S $runtime_dir/docker.sock ]]; then
        export DOCKER_HOST="unix://$runtime_dir/docker.sock"
    fi
fi

debs_dir=$(realpath "$1")
libei_dir=$(realpath "$2")
expected_version=${3:-}

[[ -d $debs_dir ]]
[[ -d $libei_dir ]]

# Static host-side verification before container execution.
if [[ -n $expected_version ]]; then
    python3 "$project/tools/upstream_sync.py" verify-debs "$debs_dir" "$expected_version"
else
    python3 "$project/tools/upstream_sync.py" verify-debs "$debs_dir"
fi
python3 "$project/tools/upstream_sync.py" verify-debs "$libei_dir"

kdeconnect_deb=$(find "$debs_dir" -maxdepth 1 -type f -name 'kdeconnect_*.deb' | head -n 1)
if [[ -z $kdeconnect_deb ]]; then
    echo "ERROR: Missing kdeconnect_*.deb in $debs_dir" >&2
    exit 1
fi
kdeconnect_depends=$(dpkg-deb -f "$kdeconnect_deb" Depends)
for req_dep in \
    gstreamer1.0-libav \
    gstreamer1.0-pipewire \
    gstreamer1.0-plugins-bad \
    gstreamer1.0-plugins-base \
    gstreamer1.0-plugins-good \
    pulseaudio-utils; do
    if ! grep -qw "$req_dep" <<<"$kdeconnect_depends"; then
        echo "ERROR: $kdeconnect_deb missing required Depends entry: $req_dep" >&2
        exit 1
    fi
done

image_tag="kdeconnect-verifier:26.04"
dockerfile_sha=$(sha256sum "$project/obs/verifier.Dockerfile" | awk '{print $1}')
rebuild_image=0
if ! docker image inspect "$image_tag" >/dev/null 2>&1; then
    rebuild_image=1
else
    created_iso=$(docker image inspect --format '{{.Created}}' "$image_tag")
    created_epoch=$(date -d "$created_iso" +%s 2>/dev/null || echo 0)
    now_epoch=$(date +%s)
    img_sha=$(docker image inspect --format '{{ index .Config.Labels "org.kdeconnect.verifier.dockerfile-sha256" }}' "$image_tag" 2>/dev/null || true)
    if (( now_epoch - created_epoch > 604800 )) || [[ $img_sha != "$dockerfile_sha" ]]; then
        rebuild_image=1
    fi
fi

if [[ $rebuild_image -eq 1 ]]; then
    docker build --pull --memory=1g \
      --label "org.kdeconnect.verifier.dockerfile-sha256=$dockerfile_sha" \
      --tag "$image_tag" \
      --file "$project/obs/verifier.Dockerfile" "$project/obs"
    docker image prune -f >/dev/null 2>&1 || true
    docker builder prune -af >/dev/null 2>&1 || true
fi

deb_checks=$(python3 "$project/tools/plugin_registry.py" deb-checks --registry "$project/plugins.toml")

docker run --rm \
  --network none \
  --security-opt=no-new-privileges:true \
  --cap-drop=ALL \
  --cap-add=CHOWN \
  --cap-add=DAC_OVERRIDE \
  --cap-add=FOWNER \
  --cap-add=SETUID \
  --cap-add=SETGID \
  --cpus=1.0 \
  --memory=1g \
  --memory-swap=1g \
  --pids-limit=256 \
  --shm-size=128m \
  -e "DEB_CHECKS=$deb_checks" \
  --mount "type=bind,src=$debs_dir,dst=/input/debs,readonly" \
  --mount "type=bind,src=$libei_dir,dst=/input/libei,readonly" \
  "$image_tag" bash -lc '
set -euo pipefail
dpkg -i /input/libei/libei1_*.deb /input/debs/kdeconnect-libs_*.deb /input/debs/qml6-module-org-kde-kdeconnect_*.deb /input/debs/kdeconnect_*.deb
bash -euo pipefail -c "$DEB_CHECKS"
dpkg -P kdeconnect qml6-module-org-kde-kdeconnect kdeconnect-libs libei1
dpkg -i /input/libei/libei1_*.deb /input/debs/kdeconnect-libs_*.deb /input/debs/qml6-module-org-kde-kdeconnect_*.deb /input/debs/kdeconnect_*.deb
bash -euo pipefail -c "$DEB_CHECKS"
dpkg -P kdeconnect qml6-module-org-kde-kdeconnect kdeconnect-libs libei1
echo "VERIFY_DEB_OK"
'
