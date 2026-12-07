# SPDX-FileCopyrightText: 2026 Dmitriy Volkov <dennshield@duck.com>
# SPDX-License-Identifier: GPL-2.0-only OR GPL-3.0-only OR LicenseRef-KDE-Accepted-GPL

import json
import os
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import tools.android_controller as android_controller
from tools.android_controller import (
    WorkstationConfig,
    build_gradle_command,
    build_gradle_env,
    find_adb,
    find_apksigner,
    parse_adb_devices,
    prune_old_android_artifacts,
    run_build_cycle,
    run_manual_install,
    select_adb_target,
    sha256_file,
    stage_verified_apk,
    verify_staged_apk_integrity,
    verify_workstation_environment,
)
from tools.install_android_timer import (
    DEFAULT_CALENDAR,
    SERVICE_NAME,
    TIMER_NAME,
    install_units,
    remove_units,
    render_service_unit,
    render_timer_unit,
    validate_calendar,
)

ROOT = Path(__file__).resolve().parents[1]


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _make_executable(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class AndroidBuilderTests(unittest.TestCase):
    def _create_fake_sdk_and_jdk(self, base: Path, *, apksigner_ok: bool = True) -> tuple[Path, Path, Path]:
        sdk = base / "sdk"
        (sdk / "platforms" / "android-35").mkdir(parents=True)
        _make_executable(sdk / "build-tools" / "36.0.0" / "apksigner", "#!/bin/sh\necho old\nexit 1\n")
        verdict = "Verifies\nVerified using v2 scheme: true\n" if apksigner_ok else "DOES NOT VERIFY\n"
        exit_code = 0 if apksigner_ok else 1
        apksigner = _make_executable(
            sdk / "build-tools" / "37.0.0" / "apksigner",
            f"#!/bin/sh\nprintf '%s' '{verdict}'\nexit {exit_code}\n",
        )
        _make_executable(sdk / "platform-tools" / "adb", "#!/bin/sh\necho 'List of devices attached'\n")

        jdk = base / "jdk"
        _make_executable(jdk / "bin" / "java", "#!/bin/sh\necho 'openjdk 25'\n")
        return sdk, jdk, apksigner

    def _create_fake_android_repos(
        self,
        base: Path,
        *,
        gradle_rc: int = 0,
        gradle_marker: Path | None = None,
    ) -> tuple[Path, Path, Path]:
        upstream = base / "upstream.git"
        subprocess.run(["git", "init", "--bare", "-q", "-b", "master", str(upstream)], check=True)

        seed = base / "seed"
        subprocess.run(["git", "init", "-q", "-b", "master", str(seed)], check=True)
        _git(seed, "config", "user.name", "Test Maintainer")
        _git(seed, "config", "user.email", "maintainer@example.invalid")
        (seed / "LICENSES").mkdir()
        (seed / "LICENSES" / "GPL-2.0-only.txt").write_text("GPL-2.0\n", encoding="utf-8")
        (seed / "README.md").write_text("Upstream KDE Connect Android\n", encoding="utf-8")
        (seed / "shared.txt").write_text("line1\n", encoding="utf-8")

        marker_line = f'echo "$@" >> "{gradle_marker}"\n' if gradle_marker else ""
        gradlew_body = (
            "#!/bin/sh\n"
            "set -eu\n"
            f"{marker_line}"
            "mkdir -p build/outputs/apk/debug .kotlin\n"
            "head_sha=$(git rev-parse HEAD)\n"
            "printf 'FAKE-APK-%s\\n' \"$head_sha\" > build/outputs/apk/debug/kdeconnect-android-debug.apk\n"
            f"exit {gradle_rc}\n"
        )
        _make_executable(seed / "gradlew", gradlew_body)
        _git(seed, "add", ".")
        _git(seed, "commit", "-q", "-m", "chore: initial upstream base")
        _git(seed, "remote", "add", "origin", str(upstream))
        _git(seed, "push", "-q", "origin", "master")

        android_src = base / "android-src"
        subprocess.run(["git", "clone", "-q", str(upstream), str(android_src)], check=True)
        _git(android_src, "config", "user.name", "Dmitriy Volkov")
        _git(android_src, "config", "user.email", "dennshield@duck.com")

        # Create two active plugin branches off base.
        for plugin_id, filename in (("alpha", "AlphaPlugin.kt"), ("beta", "BetaPlugin.kt")):
            _git(android_src, "checkout", "-q", "-b", f"work/{plugin_id}", "origin/master")
            target = android_src / "src" / filename
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                "// SPDX-FileCopyrightText: 2026 Dmitriy Volkov <dennshield@duck.com>\n"
                "// SPDX-License-Identifier: GPL-2.0-only\n"
                f"class {plugin_id.title()}Plugin\n",
                encoding="utf-8",
            )
            _git(android_src, "add", ".")
            _git(android_src, "commit", "-q", "-m", f"Add {plugin_id} plugin")

        # Leave developer working tree on work/alpha with an uncommitted edit and untracked file.
        _git(android_src, "checkout", "-q", "work/alpha")
        (android_src / "README.md").write_text("Developer local uncommitted edit\n", encoding="utf-8")
        (android_src / "untracked-notes.txt").write_text("keep me\n", encoding="utf-8")

        registry = base / "plugins.toml"
        registry.write_text(
            "version = 1\n\n"
            "[[plugins]]\n"
            'id = "alpha"\n'
            'kind = "new_plugin"\n'
            'status = "active"\n'
            'android_branch = "work/alpha"\n'
            'spec = "docs/plugins/alpha/spec.md"\n\n'
            "[[plugins]]\n"
            'id = "beta"\n'
            'kind = "new_plugin"\n'
            'status = "active"\n'
            'android_branch = "work/beta"\n'
            'spec = "docs/plugins/beta/spec.md"\n',
            encoding="utf-8",
        )
        return upstream, android_src, registry

    def test_find_apksigner_picks_highest_numeric_build_tools_and_find_adb_prefers_sdk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sdk = Path(tmp) / "sdk"
            _make_executable(sdk / "build-tools" / "9.0.0" / "apksigner", "#!/bin/sh\n")
            newest = _make_executable(sdk / "build-tools" / "37.0.0" / "apksigner", "#!/bin/sh\n")
            _make_executable(sdk / "build-tools" / "36.0.0" / "apksigner", "#!/bin/sh\n")
            # Non-executable higher version must be skipped.
            non_exec = sdk / "build-tools" / "38.0.0" / "apksigner"
            non_exec.parent.mkdir(parents=True)
            non_exec.write_text("#!/bin/sh\n", encoding="utf-8")

            adb = _make_executable(sdk / "platform-tools" / "adb", "#!/bin/sh\n")
            self.assertEqual(find_apksigner(sdk, path_env=""), newest)
            self.assertEqual(find_adb(sdk, path_env=""), adb)

    def test_gradle_command_and_env_enforce_resource_limits_and_no_ccache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            sdk, jdk, _ = self._create_fake_sdk_and_jdk(base)
            config = WorkstationConfig(
                root=base,
                state_dir=base / ".state",
                registry_path=base / "plugins.toml",
                android_src=base / "src",
                android_sdk_root=sdk,
                tmpdir=base / "tmp",
                apk_out_dir=base / "apks",
                builder_repo_dir=base / "builder",
                java_home=jdk,
                gradle_user_home=base / "gradle-home",
            )
            cmd = build_gradle_command(
                config.builder_repo_dir,
                config.tmpdir,
                ["assembleDebug", "lintDebug", "testDebugUnitTest"],
                use_nice=True,
            )
            self.assertIn("--no-daemon", cmd)
            self.assertIn("--max-workers=2", cmd)
            self.assertIn("-Dorg.gradle.jvmargs=-Xmx2048m -XX:MaxMetaspaceSize=640m", cmd)
            self.assertIn("-Dkotlin.compiler.execution.strategy=in-process", cmd)
            self.assertIn(f"-Djava.io.tmpdir={config.tmpdir}", cmd)
            self.assertEqual(cmd[-3:], ["assembleDebug", "lintDebug", "testDebugUnitTest"])

            env = build_gradle_env(
                config,
                base_env={
                    "PATH": "/usr/bin",
                    "OSC_CONFIG": "/secret/oscrc",
                    "GITHUB_TOKEN": "tok",
                    "CCACHE_DIR": "/bad/ccache",
                    "CCACHE_PREFIX": "ccache",
                },
            )
            self.assertNotIn("OSC_CONFIG", env)
            self.assertNotIn("GITHUB_TOKEN", env)
            self.assertNotIn("CCACHE_DIR", env)
            self.assertNotIn("CCACHE_PREFIX", env)
            self.assertEqual(env["ANDROID_SDK_ROOT"], str(sdk))
            self.assertEqual(env["ANDROID_HOME"], str(sdk))
            self.assertEqual(env["GRADLE_USER_HOME"], str(config.gradle_user_home))
            self.assertEqual(env["JAVA_HOME"], str(jdk))
            self.assertIn("-Xmx2048m -XX:MaxMetaspaceSize=640m", env["GRADLE_OPTS"])

    def test_verify_workstation_environment_checks_paths_and_rejects_tmpfs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            sdk, jdk, _ = self._create_fake_sdk_and_jdk(base)
            src = base / "android-src"
            (src / ".git").mkdir(parents=True)
            config = WorkstationConfig(
                root=base,
                state_dir=base / ".state",
                registry_path=base / "plugins.toml",
                android_src=src,
                android_sdk_root=sdk,
                tmpdir=base / "tmp",
                apk_out_dir=base / "apks",
                builder_repo_dir=base / "builder",
                java_home=jdk,
                gradle_user_home=base / "gradle-home",
            )
            ok = verify_workstation_environment(config, require_adb=True, check_non_tmpfs=False)
            self.assertTrue(ok.ok, ok.errors)

            with mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, stdout="tmpfs\n")):
                bad = verify_workstation_environment(config, require_adb=False, check_non_tmpfs=True)
                self.assertFalse(bad.ok)
                self.assertTrue(any("tmpfs" in err for err in bad.errors))

    def test_cycle_builds_stages_noop_rebuilds_on_drift_and_preserves_dev_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            sdk, jdk, _ = self._create_fake_sdk_and_jdk(base, apksigner_ok=True)
            marker = base / "gradle-calls.log"
            upstream, android_src, registry = self._create_fake_android_repos(base, gradle_marker=marker)

            config = WorkstationConfig(
                root=base,
                state_dir=base / ".state",
                registry_path=registry,
                android_src=android_src,
                android_sdk_root=sdk,
                tmpdir=base / "tmp",
                apk_out_dir=base / ".state" / "artifacts" / "android",
                builder_repo_dir=base / "tmp" / "kdeconnect-android-builder",
                java_home=jdk,
                gradle_user_home=base / "gradle-home",
            )

            # 1. Dry run reports planned build without invoking Gradle.
            self.assertEqual(
                run_build_cycle(
                    config,
                    upstream_url=str(upstream),
                    dry_run=True,
                    notify=False,
                    use_nice=False,
                    check_non_tmpfs=False,
                    allow_local_test=True,
                ),
                0,
            )
            self.assertFalse(marker.exists())

            # 2. First real cycle builds, verifies, stages APK, and cleans transient build/.
            rc1 = run_build_cycle(
                config,
                upstream_url=str(upstream),
                keep=2,
                notify=False,
                use_nice=False,
                check_non_tmpfs=False,
                allow_local_test=True,
            )
            self.assertEqual(rc1, 0)
            self.assertEqual(len(marker.read_text(encoding="utf-8").splitlines()), 1)

            # Developer checkout must stay completely untouched!
            self.assertEqual(_git(android_src, "rev-parse", "--abbrev-ref", "HEAD"), "work/alpha")
            self.assertEqual((android_src / "README.md").read_text(encoding="utf-8"), "Developer local uncommitted edit\n")
            self.assertTrue((android_src / "untracked-notes.txt").is_file())

            # Transient build dirs in builder mirror must be cleaned.
            self.assertFalse((config.builder_repo_dir / "build").exists())
            self.assertFalse((config.builder_repo_dir / ".kotlin").exists())

            latest1 = json.loads((config.apk_out_dir / "latest.json").read_text(encoding="utf-8"))
            apk1 = Path(latest1["path"])
            self.assertTrue(apk1.is_file())
            self.assertEqual(sha256_file(apk1), latest1["sha256"])
            self.assertTrue(Path(latest1["sha256_path"]).is_file())

            # 3. Second cycle with unchanged upstream + branches is an idempotent no-op.
            rc2 = run_build_cycle(
                config,
                upstream_url=str(upstream),
                keep=2,
                notify=False,
                use_nice=False,
                check_non_tmpfs=False,
                allow_local_test=True,
            )
            self.assertEqual(rc2, 0)
            self.assertEqual(len(marker.read_text(encoding="utf-8").splitlines()), 1)

            # 4. Advance upstream origin/master twice to verify automatic rebuild and keep=1 pruning.
            pusher = base / "pusher"
            subprocess.run(["git", "clone", "-q", str(upstream), str(pusher)], check=True)
            _git(pusher, "config", "user.name", "Upstream Dev")
            _git(pusher, "config", "user.email", "dev@example.invalid")
            for idx in (1, 2):
                (pusher / f"upstream-change-{idx}.txt").write_text(f"change {idx}\n", encoding="utf-8")
                _git(pusher, "add", ".")
                _git(pusher, "commit", "-q", "-m", f"Upstream commit {idx}")
                _git(pusher, "push", "-q", "origin", "master")
                rc_next = run_build_cycle(
                    config,
                    upstream_url=str(upstream),
                    keep=1,
                    notify=False,
                    use_nice=False,
                    check_non_tmpfs=False,
                    allow_local_test=True,
                )
                self.assertEqual(rc_next, 0)

            self.assertEqual(len(marker.read_text(encoding="utf-8").splitlines()), 3)
            remaining_apks = sorted(config.apk_out_dir.glob("*.apk"))
            self.assertEqual(len(remaining_apks), 1)
            latest_final = json.loads((config.apk_out_dir / "latest.json").read_text(encoding="utf-8"))
            self.assertEqual(remaining_apks[0].name, latest_final["filename"])

    def test_cycle_records_conflict_circuit_breaker_and_apksigner_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            sdk_bad, jdk, _ = self._create_fake_sdk_and_jdk(base, apksigner_ok=False)
            marker = base / "gradle-calls.log"
            upstream, android_src, registry = self._create_fake_android_repos(base, gradle_marker=marker)

            config = WorkstationConfig(
                root=base,
                state_dir=base / ".state",
                registry_path=registry,
                android_src=android_src,
                android_sdk_root=sdk_bad,
                tmpdir=base / "tmp",
                apk_out_dir=base / ".state" / "artifacts" / "android",
                builder_repo_dir=base / "tmp" / "kdeconnect-android-builder",
                java_home=jdk,
                gradle_user_home=base / "gradle-home",
            )

            # apksigner fails -> failed_gate + no latest.json staged.
            rc_fail = run_build_cycle(
                config,
                upstream_url=str(upstream),
                notify=False,
                use_nice=False,
                check_non_tmpfs=False,
                allow_local_test=True,
            )
            self.assertEqual(rc_fail, 1)
            self.assertFalse((config.apk_out_dir / "latest.json").exists())
            state = json.loads((config.state_dir / "sync" / "android_build.json").read_text(encoding="utf-8"))
            self.assertEqual(state["active_candidate"]["stage"], "failed_gate")
            self.assertEqual(state["active_candidate"]["status"], "apksigner_failed")
            self.assertEqual(len(marker.read_text(encoding="utf-8").splitlines()), 1)

            # Circuit breaker skips identical failing fingerprint without invoking Gradle again.
            rc_skip = run_build_cycle(
                config,
                upstream_url=str(upstream),
                notify=False,
                use_nice=False,
                check_non_tmpfs=False,
                allow_local_test=True,
            )
            self.assertEqual(rc_skip, 0)
            self.assertEqual(len(marker.read_text(encoding="utf-8").splitlines()), 1)

            # Create a rebase conflict on upstream against work/alpha.
            pusher = base / "pusher-conflict"
            subprocess.run(["git", "clone", "-q", str(upstream), str(pusher)], check=True)
            _git(pusher, "config", "user.name", "Upstream Dev")
            _git(pusher, "config", "user.email", "dev@example.invalid")
            conflict_file = pusher / "src" / "AlphaPlugin.kt"
            conflict_file.parent.mkdir(parents=True, exist_ok=True)
            conflict_file.write_text("// Conflicting upstream file\nclass UpstreamAlpha\n", encoding="utf-8")
            _git(pusher, "add", ".")
            _git(pusher, "commit", "-q", "-m", "Add conflicting AlphaPlugin.kt")
            _git(pusher, "push", "-q", "origin", "master")

            rc_conflict = run_build_cycle(
                config,
                upstream_url=str(upstream),
                notify=False,
                use_nice=False,
                check_non_tmpfs=False,
                allow_local_test=True,
            )
            self.assertEqual(rc_conflict, 1)
            state2 = json.loads((config.state_dir / "sync" / "android_build.json").read_text(encoding="utf-8"))
            self.assertEqual(state2["active_candidate"]["stage"], "rebase_conflict")
            self.assertIn("src/AlphaPlugin.kt", state2["active_candidate"]["conflict_files"])

    def test_adb_parsing_selection_and_manual_install_checks_sha256_and_user_0(self) -> None:
        raw = (
            "* daemon not running; starting now at tcp:5037\n"
            "* daemon started successfully\n"
            "List of devices attached\n"
            "USB12345               device usb:1-2 product:phone\n"
            "phone.example.invalid:5555 offline transport_id:4\n"
        )
        devices = parse_adb_devices(raw)
        self.assertEqual(len(devices), 2)
        self.assertEqual(select_adb_target(devices), ("USB12345", ""))

        sel_offline, err_offline = select_adb_target(devices, requested_serial="phone.example.invalid:5555")
        self.assertIsNone(sel_offline)
        self.assertIn("offline", err_offline)

        ambiguous = [
            {"serial": "USB12345", "state": "device", "details": ""},
            {"serial": "emulator-5554", "state": "device", "details": ""},
        ]
        sel_ambig, err_ambig = select_adb_target(ambiguous)
        self.assertIsNone(sel_ambig)
        self.assertIn("--serial", err_ambig)

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            sdk, jdk, _ = self._create_fake_sdk_and_jdk(base)
            out_dir = base / "apks"
            raw_apk = base / "in.apk"
            raw_apk.write_bytes(b"VALID-APK-BYTES")
            staged = stage_verified_apk(
                apk_src=raw_apk,
                out_dir=out_dir,
                upstream_sha="a" * 40,
                synthesized_sha="b" * 40,
                fingerprint="c" * 64,
                plugin_shas={"screenstream": "d" * 40},
                built_at=1796140000,
            )

            config = WorkstationConfig(
                root=base,
                state_dir=base / ".state",
                registry_path=base / "plugins.toml",
                android_src=base / "src",
                android_sdk_root=sdk,
                tmpdir=base / "tmp",
                apk_out_dir=out_dir,
                builder_repo_dir=base / "builder",
                java_home=jdk,
                gradle_user_home=base / "gradle-home",
            )

            # Successful manual install via Wi-Fi ADB passes --user 0 and -r.
            calls: list[list[str]] = []

            def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess:
                calls.append(list(cmd))
                if cmd[1] == "connect":
                    return subprocess.CompletedProcess(cmd, 0, stdout="connected to phone.example.invalid:5555\n")
                if cmd[1] == "devices":
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout="List of devices attached\nphone.example.invalid:5555\tdevice\n",
                    )
                if "install" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, stdout="Success\n")
                raise AssertionError(f"Unexpected adb command: {cmd}")

            with mock.patch.object(android_controller.subprocess, "run", side_effect=fake_run):
                rc = run_manual_install(config, serial="phone.example.invalid:5555", connect=True)
                self.assertEqual(rc, 0)
            self.assertEqual(calls[0][1:], ["connect", "phone.example.invalid:5555"])
            self.assertEqual(
                calls[2][1:],
                ["-s", "phone.example.invalid:5555", "install", "-r", "--user", "0", staged["path"]],
            )

            # adb connect returning rc=0 with "failed to connect" must be rejected.
            def fake_connect_fail(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess:
                return subprocess.CompletedProcess(cmd, 0, stdout="failed to connect to phone.example.invalid:5555\n")

            with mock.patch.object(android_controller.subprocess, "run", side_effect=fake_connect_fail):
                self.assertEqual(run_manual_install(config, serial="phone.example.invalid:5555", connect=True), 1)

            # Tampered APK fails SHA-256 integrity check before invoking adb.
            Path(staged["path"]).write_bytes(b"TAMPERED-BYTES")
            self.assertTrue(verify_staged_apk_integrity(Path(staged["path"]), staged["sha256"]))
            self.assertEqual(run_manual_install(config, serial="USB12345"), 1)

    def test_prune_old_android_artifacts_protects_latest_and_prunes_older_apks_and_logs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            out_dir = base / "apks"
            logs_dir = base / "logs"
            out_dir.mkdir()
            logs_dir.mkdir()

            names = [f"kdeconnect-continuity-2026120{i}-aaaaaaaaaaaa-bbbbbbbbbbbb-debug.apk" for i in range(1, 5)]
            for idx, name in enumerate(names):
                apk = out_dir / name
                sha = out_dir / f"{name}.sha256"
                log_f = logs_dir / f"android-build-{idx:012x}.log"
                apk.write_bytes(b"apk")
                sha.write_text("deadbeef\n", encoding="utf-8")
                log_f.write_text("log\n", encoding="utf-8")
                ts = 1000 + idx * 10
                os.utime(apk, (ts, ts))
                os.utime(log_f, (ts, ts))

            # Protect the oldest APK via latest.json to confirm protection overrides age.
            self.assertEqual(android_controller.DEFAULT_KEEP_APKS, 1)
            (out_dir / "latest.json").write_text(json.dumps({"filename": names[0]}), encoding="utf-8")
            res = prune_old_android_artifacts(out_dir, logs_dir, keep=2)
            self.assertEqual(res["removed_apks"], [names[1]])
            self.assertTrue((out_dir / names[0]).is_file())
            self.assertFalse((out_dir / f"{names[1]}.sha256").exists())
            self.assertTrue((out_dir / names[2]).is_file())
            self.assertTrue((out_dir / names[3]).is_file())
            self.assertEqual(len(res["removed_logs"]), 2)

    def test_systemd_timer_installer_and_wrapper_script(self) -> None:
        wrapper = (ROOT / "tools" / "run-android-builder.sh").read_text(encoding="utf-8")
        self.assertIn("flock -n 9", wrapper)
        self.assertIn("findmnt -n -o FSTYPE", wrapper)
        self.assertIn("tools/android_controller.py", wrapper)

        service = render_service_unit(ROOT)
        timer = render_timer_unit(DEFAULT_CALENDAR)
        self.assertIn("Type=oneshot", service)
        self.assertIn("Nice=10", service)
        self.assertIn("IOSchedulingClass=best-effort", service)
        self.assertIn("IOSchedulingPriority=7", service)
        self.assertNotIn("network-online.target", service)
        self.assertIn(f'WorkingDirectory="{ROOT}"', service)
        self.assertIn(f'ExecStart="{ROOT}/tools/run-android-builder.sh" cycle', service)
        self.assertIn("Persistent=true", timer)
        self.assertIn(f"OnCalendar={DEFAULT_CALENDAR}", timer)

        special_service = render_service_unit(Path("/var/tmp/my 100% dir"))
        self.assertIn('WorkingDirectory="/var/tmp/my 100%% dir"', special_service)
        self.assertIn('ExecStart="/var/tmp/my 100%% dir/tools/run-android-builder.sh" cycle', special_service)

        with self.assertRaises(ValueError):
            validate_calendar("daily\nExecStart=/bin/evil")

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_vm = base / "openjdk-21"
            _make_executable(fake_vm / "bin" / "java", "#!/bin/sh\n")
            gentoo_vm = base / "current-system-vm"
            gentoo_vm.symlink_to(fake_vm)

            orig_path = android_controller.Path

            def fake_path(val: object, *rest: object) -> Path:
                if str(val) == "/etc/java-config-2/current-system-vm" and not rest:
                    return gentoo_vm
                return orig_path(val, *rest)

            with (
                mock.patch.object(android_controller, "Path", side_effect=fake_path),
                mock.patch.object(android_controller.shutil, "which", return_value=None),
            ):
                found = android_controller.find_java_home(None, env={}, home_dir=base / "no-home")
                self.assertEqual(found, fake_vm.resolve())

        with tempfile.TemporaryDirectory() as tmp:
            unit_dir = Path(tmp) / "systemd-user"
            install_units(ROOT, unit_dir, calendar="daily", run_systemctl=False)
            self.assertTrue((unit_dir / SERVICE_NAME).is_file())
            self.assertTrue((unit_dir / TIMER_NAME).is_file())
            self.assertIn("OnCalendar=daily", (unit_dir / TIMER_NAME).read_text(encoding="utf-8"))

            removed = remove_units(unit_dir, run_systemctl=False)
            self.assertEqual(len(removed), 2)
            self.assertFalse((unit_dir / SERVICE_NAME).exists())
            self.assertFalse((unit_dir / TIMER_NAME).exists())

            # Unmanaged unit file must never be overwritten or removed.
            (unit_dir / SERVICE_NAME).write_text("[Unit]\nDescription=Manual\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                install_units(ROOT, unit_dir, run_systemctl=False)
            with self.assertRaises(ValueError):
                remove_units(unit_dir, run_systemctl=False)

    def test_host_local_env_overrides_state_local_env_and_respects_process_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            proj = base / "repo"
            state_dir = proj / ".state"
            xdg_dir = base / "xdg"
            (state_dir).mkdir(parents=True)
            (xdg_dir / "kdeconnect-plugins").mkdir(parents=True)

            (state_dir / "local.env").write_text(
                f"KDECONNECT_ANDROID_SRC={base / 'syncthing-src'}\n"
                f"ANDROID_SDK_ROOT={base / 'syncthing-sdk'}\n"
                f"TMPDIR={base / 'syncthing-tmp'}\n",
                encoding="utf-8",
            )
            (xdg_dir / "kdeconnect-plugins" / "local.env").write_text(
                f"KDECONNECT_ANDROID_SRC={base / 'host-src'}\n"
                f"ANDROID_SDK_ROOT={base / 'host-sdk'}\n"
                f"TMPDIR={base / 'host-tmp'}\n",
                encoding="utf-8",
            )

            cfg = android_controller.resolve_workstation_config(
                root=proj,
                state_dir=state_dir,
                env={"XDG_CONFIG_HOME": str(xdg_dir)},
            )
            self.assertEqual(cfg.android_src, (base / "host-src").resolve())
            self.assertEqual(cfg.android_sdk_root, (base / "host-sdk").resolve())
            self.assertEqual(cfg.tmpdir, (base / "host-tmp").resolve())

            cfg_env = android_controller.resolve_workstation_config(
                root=proj,
                state_dir=state_dir,
                env={
                    "XDG_CONFIG_HOME": str(xdg_dir),
                    "ANDROID_SDK_ROOT": str(base / "cli-sdk"),
                },
            )
            self.assertEqual(cfg_env.android_sdk_root, (base / "cli-sdk").resolve())
            self.assertEqual(cfg_env.android_src, (base / "host-src").resolve())


if __name__ == "__main__":
    unittest.main()
