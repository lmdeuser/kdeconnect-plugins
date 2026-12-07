<!-- SPDX-FileCopyrightText: 2026 Dmitriy Volkov <dennshield@duck.com> -->
<!-- SPDX-License-Identifier: GPL-2.0-only OR GPL-3.0-only OR LicenseRef-KDE-Accepted-GPL -->

# Feature Specification: One-Click ADB over Wi-Fi (`adb_wifi`)

## 1. Metadata and Scope

- **Plugin ID:** `adb_wifi` (desktop `kdeconnect_adbwifi`, Android `AdbWifiPlugin`)
- **Human owner / maintainer:** `Dmitriy Volkov <dennshield@duck.com>`
- **Desktop target:** `https://invent.kde.org/network/kdeconnect-kde.git` (branch `work/adb_wifi`, base SHA `27568643beb5395d2fbb81416a32b18bb5a33c13`)
- **Android target:** `https://invent.kde.org/network/kdeconnect-android.git` (branch `work/adb_wifi`, base SHA `6a6f7cd6cf7b3d576f653b3cfeba6eaad438faaa`)
- **Authorized Android remote build route:** Remote bounded `./gradlew --no-daemon --max-workers=2 assembleDebug lintDebug testDebugUnitTest` + `apksigner verify` via `tools/run-android-builder.sh`
- **OBS packaging targets:** `home:dwolfF:kdeconnect:staging` -> `home:dwolfF:kdeconnect` (`xUbuntu_26.04`, `x86_64`)
- **Gentoo packaging target:** Portage EAPI 8 `kdeconnect-continuity` overlay (`optfeature` for `dev-util/android-tools`)

## 2. User-Visible Goal and Platform Matrix

- **Goal:** Provide a bidirectional one-click toggle on Android (KDE Connect device button, Quick Settings tile, ongoing stop notification) and Linux desktop (`kdeconnect-app`, Plasma 6 Plasmoid menu, `kdeconnect-indicator`, KCM settings, and D-Bus) that activates Android 11+ Wireless Debugging (`adb_wifi_enabled = 1`), discovers the dynamically assigned TLS port locally on Android via `NsdManager`, connects the desktop `adb` client automatically to the pinned peer IP and port, assists optional first-time `adb pair` and `WRITE_SECURE_SETTINGS` grant, and cleanly tears down both wireless `adbd` (`adb_wifi_enabled = 0`, resetting the ephemeral port while preserving USB `adbd`) and the desktop transport (`adb disconnect <pinned_ip>:<port>`) on deactivation.
- **Supported desktop environments:** Ubuntu 26.04 LTS Wayland (`x86_64`, Tier 1 Plasma 6 and Tier 2 GNOME via `kdeconnect-indicator`) and Gentoo Linux `systemd` Wayland (`amd64`, `~arm64`, Tier 1 Plasma 6). Requires an external `adb` binary at runtime (`Suggests: adb` on Ubuntu, `optfeature` `dev-util/android-tools` on Gentoo); degrades gracefully with a clear UI error when `adb` is absent.
- **Supported Android API levels:** Android 11 (API 30) through Android 16/17+ (API 36–37) via `NsdManager` (`NsdResolveQueue` on API 30–33, `registerServiceInfoCallback` + `getHostAddresses` on API 34+, `ACCESS_LOCAL_NETWORK` check on API 37). OEM quirks (Xiaomi MIUI/HyperOS security debugging toggle, OnePlus/Oppo/Realme permission monitoring toggle, Samsung One UI Auto Blocker) are surfaced as actionable setup guidance in plugin settings.

## 3. Reuse and Architecture Boundaries

- **Existing plugins and infrastructure reused:**
  - KDE Connect paired mutual-TLS transport (`Device::sendPacket` / `LanDeviceLink::hostAddress()` via `Device::getLocalIpAddress()`, matching upstream `plugins/sftp/mounter.cpp` and `plugins/virtualmonitor/virtualmonitorplugin.cpp`).
  - Android `NsdResolveQueue` (`backends/lan/NsdResolveQueue.kt`) for API 30–33 serialized mDNS resolution and `ClipboardTileService` (`plugins/clipboard/ClipboardTileService.kt`) pattern for Quick Settings `TileService`.
  - Existing KDE Connect D-Bus/QML registration and Kirigami `KdeConnectPluginConfig` KCM patterns (`plugins/bt_audio_switch/`, `plugins/remote_auth/`).
- **New plugin components:**
  - Desktop (`work/adb_wifi`): `plugins/adb_wifi/` (`adbwifilogic.{h,cpp}`, `adbwifiplugin.{h,cpp}`, `adbwifitest.cpp`, `kdeconnect_adbwifi.json`, `kdeconnect_adbwifi.json.license`, `kdeconnect_adbwifi_config.qml`, `CMakeLists.txt`), `plasmoid/package/contents/ui/AdbWifi.qml`, and minimal conflict-free hooks in `plugins/CMakeLists.txt`, `dbusinterfaces/*`, `declarativeplugin/kdeconnectdeclarativeplugin.h`, `app/qml/DevicePage.qml`, `plasmoid/package/contents/ui/DeviceDelegate.qml` (overflow menu only, preserving `work/screenstream` header anchors), and `indicator/deviceindicator.cpp`.
  - Android (`work/adb_wifi`): `plugins/adbwifi/` (`AdbWifiProtocol.kt`, `AdbWifiPortDiscoverer.kt`, `AdbWifiController.kt`, `AdbWifiPlugin.kt`, `AdbWifiTileService.kt`, `AdbWifiActionReceiver.kt`, `AdbWifiSettingsFragment.kt`), `res/values/strings_adb_wifi.xml`, `res/xml/adbwifiplugin_preferences.xml`, JUnit tests (`AdbWifiProtocolTest.kt`, `AdbWifiControllerTest.kt`), and manifest entries (`WRITE_SECURE_SETTINGS` with `tools:ignore="ProtectedPermissions"` matching existing `READ_LOGS` precedent, `AdbWifiTileService`, and non-exported `AdbWifiActionReceiver`).
- **Session and capability isolation:**
  - Disabled by default (`EnabledByDefault = false` / `isEnabledByDefault = false`).
  - Deactivation always runs phone-first (`best-effort adb -s <pinned_ip>:<port> reverse --remove-all` -> Android `adb_wifi_enabled = 0` -> desktop targeted `adb disconnect <pinned_ip>:<port>` and optional matched mDNS service disconnect). Never invokes bare `adb disconnect` or `adb forward --remove-all` (which globally wipes host forwards across all USB/AVD transports in AOSP `adb`). Optional `adb kill-server` runs only when `killServerWhenIdle` is explicitly enabled (`false` by default) and `adb devices` reports zero remaining devices.
  - USB debugging (`adbd` over USB) remains intact when wireless debugging is stopped (`!mIsAdbUsbEnabled && !mIsAdbWifiEnabled` in AOSP `AdbService`).

## 4. Protocol, Security, and Consent Model

- **Packet types and schema:**
  - `kdeconnect.adbwifi.request` (Desktop -> Android): `{"action": "enable"|"disable"|"status"|"pair_start"|"pair_stop"}`.
  - `kdeconnect.adbwifi.state` (Android -> Desktop): `{"state": "inactive"|"enabling"|"awaiting_bssid_trust"|"active"|"disabling"|"error", "port": int (0 or 1024..65535), "canToggle": bool, "managed": bool, "packageName": "org.kde.kdeconnect_tp"|"org.kde.kdeconnect_tp.debug", "errorCode": string (<= 64 ASCII), "mdnsServiceName": string (optional, <= 96)}`.
  - `kdeconnect.adbwifi.pair` (Android -> Desktop): `{"active": bool, "pairingPort": int (0 or 1024..65535)}`.
- **Untrusted input validation:**
  - Desktop completely ignores any `ip` or `host` field in incoming packets and binds strictly to `device()->getLocalIpAddress()`. Rejects null, loopback, multicast, broadcast, and unspecified addresses; validates IPv6 `scopeId` against `^[A-Za-z0-9_.:-]{1,15}$`; formats IPv6 as `[addr]:port`.
  - Desktop validates `port` strictly as integer in `[1024, 65535]`, validates `mdnsServiceName` against `^adb-[A-Za-z0-9._-]{1,88}$`, validates `packageName` against the exact 2-element KDE Connect allowlist before running `pm grant`, validates 6-digit pairing PIN strictly against `^[0-9]{6}$`, and feeds the PIN exclusively over `QProcess` `stdin` (`CloseFileDescriptors`, no shell, never in `argv` or network packets).
  - Desktop discovers `adb` strictly via `QStandardPaths::findExecutable("adb")`, `$ANDROID_SDK_ROOT/platform-tools/adb`, or `$ANDROID_HOME/platform-tools/adb` (no arbitrary user command field in KCM), enforces bounded process timeouts, parses `adb connect` stdout (never trusting exit code `0`), and verifies `adb -s <endpoint> get-state == "device"`.
  - Android filters `_adb-tls-connect._tcp` and `_adb-tls-pairing._tcp` mDNS records by comparing raw `InetAddress.address` bytes against local interface addresses and probing loopback occupancy (`ServerSocket.bind(InetAddress.getLoopbackAddress(), port)` `BindException`), preventing LAN peer spoofing and stale mDNS cache reuse.
- **Permissions, consent, and auto-teardown:**
  - Programmatic toggle uses `android.permission.WRITE_SECURE_SETTINGS` granted once via `adb shell pm grant <pkg> android.permission.WRITE_SECURE_SETTINGS` (no root, no Shizuku). Without the grant, Android degrades gracefully to read-only `ContentObserver` monitoring, opens Developer Options (`toggle_adb_wireless`), and pushes the discovered port once enabled manually.
  - Desktop triggers phone-first cleanup on `~AdbWifiPlugin()`, `QCoreApplication::aboutToQuit`, and `org.freedesktop.login1` (`PrepareForSleep` / `PrepareForShutdown`).
  - Android maintains an explicit `managedSessionActive` flag so disconnect grace timeout (default 5 min, configurable, `0` = disabled) and max session duration (default 60 min, configurable, `0` = unlimited) auto-disable only plugin-managed sessions while showing a transparent ongoing notification with a one-tap Stop action.
  - Upstream KDE Invent note: because adding `WRITE_SECURE_SETTINGS` to the unified `AndroidManifest.xml` warrants maintainer review for Google Play console compliance, Gate 5 records this explicitly for prior discussion on `kdeconnect@kde.org`.

## 5. Acceptance Evidence and Test Plan

- **Build-time tests (`ctest` / Android JUnit):**
  - Desktop `ctest` (`adbwifitest`): peer address SSRF rejection (loopback/multicast/unspecified/null/bad scopeId), IPv4 and IPv6 bracket formatting, port bounds `[1024, 65535]`, ignored packet `ip` field, `adb connect` exit-code-0 stdout parsing, `adb get-state` and `adb devices` parsing (USB/AVD protection for `killServerWhenIdle`), 6-digit PIN validation, and `packageName` allowlist enforcement.
  - Android JUnit (`AdbWifiProtocolTest`, `AdbWifiControllerTest`): packet parsing/validation, local IP raw-byte matching, `0 -> 1` enable and `1 -> 0` BSSID-trust bounce detection, disable cleanup, and managed-session watchdog behavior.
- **OBS and Gentoo package checks:** `plugins.toml` verifies `kdeconnect_adbwifi.so`, `/usr/share/kdeconnect/kdeconnect_adbwifi_config.qml`, and `/usr/share/plasma/plasmoids/org.kde.kdeconnect/contents/ui/AdbWifi.qml`; `obs/kdeconnect/debian/control` declares `Suggests: adb`; `tools/gentoo_packaging.py` emits `optfeature` for `dev-util/android-tools`.
- **Virtual-first Gate 4a and authorized Gate 4b matrix:** Verify compiled APK on API 35 AVD (`pm grant` transition, `0 -> 1 -> 0` port rotation, `NsdManager` discovery, USB/emulator non-interference, negative-path packet/logcat audit) and desktop `.deb` via OBS `ctest`/`lintian`/offline Docker verification before requesting explicit user authorization for physical hardware verification.
- **Open design questions:** Resolved during human design review (privilege model, bidirectional surfaces, phone-first targeted teardown, assisted `adb pair` + allowlisted `pm grant`, `isEnabledByDefault = false`, and watchdog defaults).
