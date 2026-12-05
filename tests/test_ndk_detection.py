from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from libmpv_build import builder, toolchains
from libmpv_build.config import load_lock


class NdkDetectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.lock = load_lock()
        self.revision = "30.0.16248370"
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        environment = mock.patch.dict(os.environ, {}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)

    def make_ndk(self, path: Path, revision: str | None = None) -> Path:
        path.mkdir(parents=True)
        (path / "source.properties").write_text(
            f"Pkg.Revision = {revision or self.revision}\n", encoding="utf-8"
        )
        return path.resolve()

    def run_container(
        self, targets: list[str], *, build_all: bool = False, ndk: str | None = None
    ) -> list[str]:
        with (
            mock.patch("libmpv_build.builder.require_executable"),
            mock.patch(
                "libmpv_build.builder.build_container_image",
                return_value="libmpv-build:test",
            ),
            mock.patch("libmpv_build.builder.run_cmd") as run,
        ):
            builder.run_in_container(
                self.lock,
                targets,
                build_all=build_all,
                ndk=ndk,
                toolchain=None,
                verify_cache=False,
                root=self.root,
            )
        run.assert_called_once()
        return run.call_args.args[0]

    def test_sdk_selects_numeric_version_directory(self) -> None:
        sdk = self.root / "sdk"
        expected = sdk / "ndk" / self.revision
        expected.mkdir(parents=True)
        (sdk / "ndk/20.0.0").mkdir()
        (sdk / "ndk/invalid-version").mkdir()
        (sdk / "ndk/31.0.0").write_text("not a directory\n")
        with mock.patch.dict(os.environ, {"ANDROID_HOME": str(sdk)}, clear=True):
            self.assertEqual(toolchains.find_local_android_ndk(), expected)

    def test_sdk_sorts_directory_versions_numerically(self) -> None:
        sdk = self.root / "sdk"
        for revision in ("29.9.99999999", "30.9.99999999", "30.10.9", "30.10.10"):
            (sdk / "ndk" / revision).mkdir(parents=True)
        with mock.patch.dict(os.environ, {"ANDROID_HOME": str(sdk)}, clear=True):
            self.assertEqual(
                toolchains.find_local_android_ndk(), sdk / "ndk/30.10.10"
            )

    def test_sdk_environment_expands_home_directory(self) -> None:
        expected = self.make_ndk(self.root / "sdk home/ndk" / self.revision)
        with mock.patch.dict(
            os.environ, {"HOME": str(self.root), "ANDROID_HOME": "~/sdk home"}
        ):
            self.assertEqual(toolchains.find_local_android_ndk(), expected)

    def test_explicit_ndk_takes_priority_over_environment(self) -> None:
        explicit = self.make_ndk(self.root / "explicit")
        sdk = self.root / "sdk"
        self.make_ndk(sdk / "ndk" / self.revision)
        with mock.patch.dict(os.environ, {"ANDROID_HOME": str(sdk)}):
            self.assertEqual(
                toolchains.find_local_android_ndk(str(explicit)), explicit
            )

    def test_invalid_explicit_ndk_fails_instead_of_using_environment(self) -> None:
        sdk = self.root / "sdk"
        self.make_ndk(sdk / "ndk" / self.revision)
        too_old = self.make_ndk(self.root / "too-old", revision="20.0.0")
        with mock.patch.dict(os.environ, {"ANDROID_HOME": str(sdk)}):
            for candidate in (self.root / "missing", too_old):
                with (
                    self.subTest(candidate=candidate.name),
                    self.assertRaises(RuntimeError),
                ):
                    toolchains.find_local_android_ndk(str(candidate))

    def test_local_lookup_without_a_match_never_downloads(self) -> None:
        with mock.patch("libmpv_build.toolchains.restore_toolchain_archive") as restore:
            self.assertIsNone(toolchains.find_local_android_ndk())
        restore.assert_not_called()

    def test_resolver_reuses_sdk_ndk_without_download(self) -> None:
        sdk = self.root / "sdk"
        expected = self.make_ndk(sdk / "ndk" / self.revision)
        with (
            mock.patch.dict(os.environ, {"ANDROID_HOME": str(sdk)}),
            mock.patch("libmpv_build.toolchains.restore_toolchain_archive") as restore,
        ):
            self.assertEqual(
                toolchains.resolve_android_ndk(self.lock, None, self.root / "cache"),
                expected,
            )
        restore.assert_not_called()

    def test_resolver_downloads_configured_archive_when_no_local_ndk_matches(self) -> None:
        archive_root = self.root / "archive"
        expected = self.make_ndk(archive_root / "android-ndk-r30")
        cache = self.root / "cache"
        with mock.patch(
            "libmpv_build.toolchains.restore_toolchain_archive",
            return_value=archive_root,
        ) as restore:
            self.assertEqual(
                toolchains.resolve_android_ndk(
                    self.lock, None, cache, verify_cache=True
                ),
                expected,
            )
        restore.assert_called_once_with(
            self.lock.toolchains["android"].raw, cache, verify_cache=True
        )

    def test_android_container_mounts_sdk_ndk_read_only_with_spaces_in_path(
        self,
    ) -> None:
        sdk = self.root / "Android SDK"
        expected = self.make_ndk(sdk / "ndk" / self.revision)
        with mock.patch.dict(
            os.environ,
            {"ANDROID_HOME": str(sdk)},
            clear=True,
        ):
            command = self.run_container(["android-arm64-v8a"])
        self.assertIn(f"{expected}:/workspace/{expected.relative_to(self.root)}:ro", command)
        self.assertEqual(command[command.index("--ndk") + 1], f"/workspace/{expected.relative_to(self.root)}")

    def test_all_targets_container_mounts_auto_detected_ndk(self) -> None:
        sdk = self.root / "sdk"
        expected = self.make_ndk(sdk / "ndk" / self.revision)
        with mock.patch.dict(os.environ, {"ANDROID_HOME": str(sdk)}):
            command = self.run_container(
                ["android-arm64-v8a", "android-x86_64", "windows-x64", "linux-x64"],
                build_all=True,
            )
        self.assertIn("--all", command)
        self.assertIn(f"{expected}:/workspace/{expected.relative_to(self.root)}:ro", command)
        self.assertEqual(command[command.index("--ndk") + 1], f"/workspace/{expected.relative_to(self.root)}")

    def test_non_android_container_does_not_probe_local_ndk(self) -> None:
        for target in ("linux-x64", "windows-x64"):
            with self.subTest(target=target):
                with mock.patch("libmpv_build.builder.find_local_android_ndk") as find:
                    command = self.run_container([target])
                find.assert_not_called()
                self.assertNotIn("--ndk", command)

    def test_explicit_container_ndk_overrides_sdk_auto_detection(self) -> None:
        expected = self.make_ndk(self.root / "explicit ndk")
        with mock.patch("libmpv_build.builder.find_local_android_ndk") as find:
            command = self.run_container(["android-x86_64"], ndk=str(expected))
        find.assert_not_called()
        self.assertIn(f"{expected}:/workspace/{expected.relative_to(self.root)}:ro", command)
        self.assertEqual(command[command.index("--ndk") + 1], f"/workspace/{expected.relative_to(self.root)}")

    def test_external_container_ndk_keeps_its_absolute_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            expected = self.make_ndk(Path(td) / "external ndk")
            command = self.run_container(["android-x86_64"], ndk=str(expected))
        self.assertIn(f"{expected}:{expected}:ro", command)
        self.assertEqual(command[command.index("--ndk") + 1], str(expected))

    def test_container_without_local_ndk_keeps_container_download_fallback(
        self,
    ) -> None:
        with mock.patch("libmpv_build.toolchains.restore_toolchain_archive") as restore:
            command = self.run_container(["android-x86_64"])
        self.assertNotIn("--ndk", command)
        restore.assert_not_called()


if __name__ == "__main__":
    unittest.main()
