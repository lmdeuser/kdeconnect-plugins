<!-- SPDX-FileCopyrightText: 2026 Dmitriy Volkov <dennshield@duck.com> -->
<!-- SPDX-License-Identifier: GPL-2.0-only OR GPL-3.0-only OR LicenseRef-KDE-Accepted-GPL -->

# Feature Specification: Phone Biometric Confirmation and Session Unlock (`remote_auth`)

## 1. Metadata and Scope

- **Plugin ID:** `remote_auth` (desktop `kdeconnect_remoteauth`, Android `RemoteAuthPlugin`)
- **Human owner / maintainer:** `Dmitriy Volkov <dennshield@duck.com>`
- **Desktop target:** `https://invent.kde.org/network/kdeconnect-kde.git` (branch `work/remote_auth`, base SHA `27568643beb5395d2fbb81416a32b18bb5a33c13`)
- **Android target:** `https://invent.kde.org/network/kdeconnect-android.git` (branch `work/remote_auth`, base SHA `6a6f7cd6cf7b3d576f653b3cfeba6eaad438faaa`)
- **Authorized Android build route:** Local bounded `./gradlew assembleDebug lintDebug testDebugUnitTest` + `apksigner verify`
- **OBS packaging targets:** `home:dwolfF:kdeconnect:staging` -> `home:dwolfF:kdeconnect` (`xUbuntu_26.04`, `x86_64`)

## 2. User-Visible Goal and Platform Matrix

- **Goal:** Allow the desktop user to confirm privileged desktop operations (e.g., unlock an idle desktop session or respond to a custom D-Bus/app verification prompt) via an explicit Android `BiometricPrompt` confirmation showing the desktop host name and action summary.
- **Supported desktop environments:** Ubuntu 26.04 LTS Wayland (`x86_64`) with `org.freedesktop.login1.Session` (`Unlock`) and session D-Bus API (`org.kde.kdeconnect.device.remoteauth`). Note: PAM/polkit system-wide replacement is out of scope without a separate root PAM module and is documented explicitly as unverified/excluded unless a follow-up PAM helper is approved.
- **Supported Android API levels:** Android 11 (API 30) through Android 15+ (API 35+) using `androidx.biometric.BiometricPrompt` (`BIOMETRIC_STRONG | DEVICE_CREDENTIAL`).

## 3. Reuse and Architecture Boundaries

- **Existing plugins reused:** Existing `LockDevicePlugin` (`plugins/lockdevice/`) pattern for `org.freedesktop.login1` interaction over system D-Bus and KDE Connect's paired mutual-TLS link (`Device::sendPacket` over TLS).
- **New plugin components (planned Wave 2):**
  - Desktop `plugins/remote_auth/`: `RemoteAuthPlugin` and `RemoteAuthManager` managing cryptographically random challenges, TTL timers (emitting `expired` for pruned challenges), rate-limiting, OpenSSL 3.x ECDSA P-256 `SHA256withECDSA` signature verification and per-device X.509 SPKI public key pinning (`pinnedKeyFingerprint`, `resetPinnedKey`), `kdeconnect_remoteauth_config.qml` KCM settings, `RemoteAuthDbusInterface` + `app/qml/DevicePage.qml` action, and opt-in `login1` unlock (`unlockAllowed` setting, default `false`, emitting `challengeResolved` after async `login1.Unlock()` finishes).
  - Android `plugins/remoteauth/`: `RemoteAuthPlugin.kt`, `RemoteAuthKeystore.kt` (per-device `AndroidKeyStore` ECDSA P-256 keypair bound to `AUTH_BIOMETRIC_STRONG | AUTH_DEVICE_CREDENTIAL`), and `singleTop` `RemoteAuthPromptActivity.kt` signing via `BiometricPrompt.CryptoObject`.
- **Session and capability isolation:** When `remote_auth` is disabled or `unlockAllowed` is `false`, `login1` session unlock packets are ignored regardless of TLS pairing state.

## 4. Protocol, Security, and Consent Model

- **Packet types and schema:**
  - `kdeconnect.remoteauth.request` (Desktop -> Android): `{"challengeId": string, "nonce": base64 (32 bytes), "purpose": "confirm"|"unlock", "summary": string, "ttlMs": int}`.
  - `kdeconnect.remoteauth` (Android -> Desktop): `{"challengeId": string, "nonce": base64, "approved": bool, "authType": "biometric"|"credential"|"denied", "keyAlgorithm": "ECDSA_P256_SHA256", "signature": base64 (ASN.1 DER), "publicKey": base64 (X.509 SPKI DER)}` (cryptographic fields required whenever `approved == true`).
  - Canonical signed payload (UTF-8): `kdeconnect.remoteauth.v2|<challengeId>|<nonceBase64>|<purpose>`.
- **Untrusted input validation and replay defenses:**
  - Desktop generates a 256-bit CSPRNG nonce (`QRandomGenerator::system()`), stores active pending challenge (bounded map `<= 4`), enforces strict `30000 ms` expiration TTL, single-use consumption (`take()` before evaluation), bounded field prechecks, rate-limiting (`max 5 failures / minute`), and OpenSSL 3.x ECDSA P-256 signature verification against the pinned device public key (TOFU on first valid signed approval; `key_mismatch` rejects key rotation until explicit KCM reset).
  - Reject any response with mismatched `challengeId`, mismatched `nonce`, expired timestamp, missing/invalid ECDSA signature, key mismatch, or `approved != true`.
  - Android refuses background silent approval, enforces strict input length caps before Base64/sanitization, and always requires an interactive `BiometricPrompt` + `CryptoObject` unlock showing device name and action summary.

## 5. Acceptance Evidence and Test Plan

- **Build-time tests (`ctest` / JUnit):**
  - Desktop `ctest`: valid nonce acceptance, replay of consumed nonce rejected, expired challenge (`> 30 s`) rejected, forged/mismatched nonce rejected, rate limiter blocks bursts, opt-in gate blocks `unlock` when `unlockAllowed == false`.
  - Android JUnit: challenge schema clamping and rejection of oversized/malformed summaries.
- **OBS package checks:** `plugins.toml` verifies `kdeconnect_remoteauth.so` in staged `.deb`.
- **Live device matrix:** Lock Ubuntu Wayland desktop -> trigger `BiometricPrompt` on paired Android 15 phone -> verify explicit approval unlocks session only when enabled, and verify denial/timeout leaves session locked.
- **Open design questions:** Resolved (uses platform API 30+ `android.hardware.biometrics.BiometricPrompt` directly without external Gradle dependencies).
