<!-- SPDX-FileCopyrightText: 2026 Dmitriy Volkov <dennshield@duck.com> -->
<!-- SPDX-License-Identifier: GPL-2.0-only OR GPL-3.0-only OR LicenseRef-KDE-Accepted-GPL -->

# Feature Specification: Phone Camera, Microphone, and Document Scan (`continuity_camera`)

## 1. Metadata and Scope

- **Plugin ID:** `continuity_camera` (desktop `kdeconnect_continuitycamera` + `kdeconnect-continuitycamera-bridge`)
- **Human owner / maintainer:** `Dmitriy Volkov <dennshield@duck.com>`
- **Desktop target:** `https://invent.kde.org/network/kdeconnect-kde.git` (branch `work/continuity_camera`, base SHA `27568643beb5395d2fbb81416a32b18bb5a33c13`)
- **Android target:** `https://invent.kde.org/network/kdeconnect-android.git` (branch `work/continuity_camera`, base SHA `6a6f7cd6cf7b3d576f653b3cfeba6eaad438faaa`)
- **Authorized Android build route:** Local bounded `./gradlew assembleDebug lintDebug testDebugUnitTest` + `apksigner verify`
- **OBS packaging targets:** `home:dwolfF:kdeconnect:staging` -> `home:dwolfF:kdeconnect` (`xUbuntu_26.04`, `x86_64`)

## 2. User-Visible Goal and Platform Matrix

- **Goal:** Use the paired Android phone over Wi-Fi as a virtual PipeWire webcam and microphone on Linux desktop apps (browsers, Zoom, OBS Studio, Meet) and import single captured photos or multi-page scanned PDFs on demand from the desktop.
- **Supported desktop environments:** Ubuntu 26.04 LTS Wayland (`x86_64`, Tier 1 Plasma 6 / Tier 2 GNOME via `kdeconnect-indicator`) and Gentoo Linux Systemd (`amd64`/`~arm64`, Tier 1 Plasma 6 Wayland) with PipeWire + GStreamer (`pipewiresink`, `appsrc`, `h264parse`, `avdec_h264`). Virtual camera/mic nodes are created purely in userspace via PipeWire with per-device sanitized `node.name` (`kdeconnect_continuity_camera_<id>` / `kdeconnect_continuity_mic_<id>`) without requiring `v4l2loopback`. Legacy `v4l2loopback` mirroring is opt-in (disabled by default in `kdeconnect_continuitycamera_config.qml`), runs in an isolated GStreamer pipeline so V4L2 errors never interrupt PipeWire, and matches only a dedicated `"KDE Connect"` loopback card or explicit `/dev/videoN` path.
- **Supported Android API levels:** Android 11 (API 30) through Android 15+ (API 35+) using Camera2 (`android.hardware.camera2`) and `AudioRecord` (`MediaRecorder.AudioSource.MIC` with fallback `VOICE_RECOGNITION` / `DEFAULT`, 20 ms `1920`-byte chunks at 48 kHz mono, and `THREAD_PRIORITY_URGENT_AUDIO`; `ContinuityStreamQueue` prioritizes audio chunks ahead of queued video frames with `maxAudioChunks = 24` and oldest-chunk eviction).

## 3. Reuse and Architecture Boundaries

- **Existing plugins reused:** KDE Connect mutual-TLS `NetworkPacket` streaming payloads (`payloadSize = -1`) for live camera H.264/PCM transport, `SharePlugin` (`kdeconnect.share.request`) or dedicated result transfer for on-demand photo/PDF scan delivery into the user's configured download directory, and `screenstream`'s out-of-process helper pattern isolating GStreamer crashes from `kdeconnectd`.
- **New plugin components (planned Wave 2):**
  - Desktop `plugins/continuity_camera/`: `kdeconnect_continuitycamera.so` (`KdeConnectPlugin` + D-Bus controls `startCamera`, `startDefaultCamera`, `stopCamera`, `switchLens`, `toggleLens`, `requestPhotoCapture`, `requestDocumentScan`, properties `active`, `isStreaming`, `state`, `currentLens`, `lastError`), `kdeconnect_continuitycamera_config.qml` KCM settings, QML `ContinuityCameraDbusInterface` / `app/qml/DevicePage.qml`, `indicator/deviceindicator.cpp` (Tier 2 GNOME), and Plasma tray `plasmoid/package/contents/ui/` (`ContinuityCamera.qml`, `DeviceDelegate.qml`), plus `kdeconnect-continuitycamera-bridge` (isolated primary PipeWire video pipeline + optional opt-in V4L2 pipeline + PipeWire mic audio pipeline, with 250 ms `GstBus` error draining).
  - Android `plugins/continuitycamera/`: `ContinuityCameraPlugin.kt` (exposing `Start webcam stream`, `Stop camera stream`, `Switch camera lens`, `Capture photo / scan`, and `Scan document (PDF)` UI buttons; standard tap notifications without `setFullScreenIntent`), `ContinuityCameraService.kt` (`FOREGROUND_SERVICE_CAMERA` / `FOREGROUND_SERVICE_MICROPHONE`), `ContinuityCameraCaptureActivity.kt` (interactive Allow/Deny consent dialog without `setShowWhenLocked`, plus photo/multi-page scan PDF generator persisting pages across rotation in `cacheDir`).
- **Session and capability isolation:** Disabled/stopped state tears down PipeWire sources and releases Android camera/mic hardware immediately without affecting `screenstream` or `mpris`.

## 4. Protocol, Security, and Consent Model

- **Packet types and schema:**
  - `kdeconnect.continuitycamera.request`: `{"action": "start_stream"|"stop_stream"|"capture_photo"|"scan_document"|"switch_lens", "maxWidth": int, "maxHeight": int, "fps": int, "includeMic": bool}`.
  - `kdeconnect.continuitycamera`: `{"event": "state"|"stream_open"|"capture_result"|"stopped", ...}` reusing fixed binary header framing (`magic`, `kind`, `flags`, bounded `payload_length`, `pts_us`) for live streams and size-capped JPEG/PDF payloads for capture import.
- **Untrusted input validation:** Strictly clamp resolution (`[320..1920]`), fps (`[10..60]`), control JSON (`<= 8192` bytes), and imported JPEG/PDF payload size (`<= 50 MiB`); reject unsupported paths/filenames.
- **Permissions and consent:** Runtime `CAMERA` and optional `RECORD_AUDIO` permissions on Android; foreground service notifications visible whenever camera/mic are active; manual capture requires user confirmation on phone UI before returning a photo or PDF scan.

## 5. Acceptance Evidence and Test Plan

- **Build-time tests:** `ctest` unit tests for protocol state machine, resolution/fps clamping, binary frame parser bounds, and `plugins.toml` ELF/GStreamer checks (`pipewiresink`, `appsrc`, `h264parse`, `avdec_h264`); Android JUnit packet/capture-request validation.
- **OBS package checks:** Verify `kdeconnect_continuitycamera.so`, `kdeconnect-continuitycamera-bridge`, and `gstreamer1.0-pipewire` runtime integration.
- **Live device matrix:** Stream Android camera+mic into `firefox`/`obs`/`pw-top` on Ubuntu 26.04 Wayland, verify lens switch (front/rear), permission-denied fallback, photo capture import, and clean PipeWire teardown on stop/disconnect.
- **Open design questions:** Resolved (`gstreamer1.0-pipewire` added to `obs/kdeconnect/debian/control` and `obs/verifier.Dockerfile`; `pipewiresink` uses `mode=2` (`provide`) with dynamic `stream-properties`).
