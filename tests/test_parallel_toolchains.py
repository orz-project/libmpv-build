from __future__ import annotations

import os
import shlex
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from libmpv_build.config import TARGETS, load_lock, load_profiles
from libmpv_build.toolchains import linker_parallel_flags, prepare_toolchain


class ParallelToolchainTests(unittest.TestCase):
    def prepare(self, target: str, prefix: Path, jobs: int):
        lock = load_lock()
        profile = load_profiles()[target]
        with (
            mock.patch.dict(
                os.environ,
                {
                    "LIBMPV_BUILD_CONTAINER": "1",
                    "LDFLAGS": "-Wl,--threads=1",
                },
                clear=True,
            ),
            mock.patch(
                "libmpv_build.toolchains.resolve_android_ndk",
                return_value=prefix.parent / "ndk",
            ),
            mock.patch(
                "libmpv_build.toolchains.require_executable",
                side_effect=lambda name: str(prefix.parent / "llvm/bin" / name),
            ),
            mock.patch(
                "libmpv_build.toolchains.capture_cmd",
                side_effect=lambda command: (
                    "ldd (Ubuntu GLIBC 2.43) 2.43"
                    if command[0] == "ldd"
                    else "clang version 21"
                ),
            ),
            mock.patch.object(Path, "is_file", return_value=True),
            mock.patch.object(Path, "read_text", return_value='VERSION_ID="26.04"'),
        ):
            return prepare_toolchain(
                lock,
                profile,
                prefix,
                jobs=jobs,
                toolchain=str(prefix.parent / "mingw"),
            )

    def test_all_target_compilers_keep_full_lto_and_use_requested_link_budget(self):
        for target in TARGETS:
            for jobs in (1, 16):
                with (
                    self.subTest(target=target, jobs=jobs),
                    tempfile.TemporaryDirectory() as td,
                ):
                    tc = self.prepare(target, Path(td) / "prefix", jobs)
                    self.assertEqual(tc.jobs, jobs)
                    self.assertIn("-flto=full", tc.cflags)
                    self.assertIn("-flto=full", tc.cxxflags)
                    self.assertIn("-flto=full", tc.ldflags)
                    self.assertIn(f"-Wl,--threads={jobs}", tc.ldflags)
                    if tc.profile.system == "windows":
                        self.assertIn(
                            f"-Wl,--Xlink=/opt:lldltopartitions={jobs}", tc.ldflags
                        )
                        self.assertNotIn(f"-Wl,--lto-partitions={jobs}", tc.ldflags)
                    else:
                        self.assertIn(f"-Wl,--lto-partitions={jobs}", tc.ldflags)
                        self.assertFalse(
                            any("--Xlink" in flag for flag in tc.ldflags)
                        )
                    for flag in linker_parallel_flags(tc.profile.system, jobs):
                        self.assertIn(flag, shlex.split(tc.env["LDFLAGS"]))
                    self.assertFalse(any("{jobs}" in flag for flag in tc.ldflags))

    def test_invalid_link_budgets_fail_before_toolchain_discovery(self):
        for jobs in (0, -1):
            with (
                self.subTest(jobs=jobs),
                self.assertRaisesRegex(ValueError, "positive"),
            ):
                linker_parallel_flags("linux", jobs)
            with (
                self.subTest(jobs=jobs),
                self.assertRaisesRegex(ValueError, "positive"),
            ):
                prepare_toolchain(
                    load_lock(), load_profiles()["linux-x64"], Path("/prefix"), jobs=jobs
                )

    def test_all_targets_require_container_before_discovering_tools(self) -> None:
        lock = load_lock()
        profiles = load_profiles()
        for target in TARGETS:
            with self.subTest(target=target), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                with (
                    mock.patch.dict(os.environ, {"LIBMPV_BUILD_CONTAINER": ""}),
                    mock.patch("libmpv_build.toolchains.resolve_android_ndk") as ndk,
                    mock.patch("libmpv_build.toolchains.restore_toolchain_archive") as restore,
                    mock.patch("libmpv_build.toolchains.capture_cmd") as capture,
                    mock.patch("libmpv_build.toolchains.require_executable") as require,
                    self.assertRaisesRegex(RuntimeError, "requires.*build container"),
                ):
                    prepare_toolchain(
                        lock,
                        profiles[target],
                        root / "prefix",
                        cache_root=root / "cache",
                        jobs=1,
                    )
                ndk.assert_not_called()
                restore.assert_not_called()
                capture.assert_not_called()
                require.assert_not_called()
                self.assertEqual(list(root.iterdir()), [])
