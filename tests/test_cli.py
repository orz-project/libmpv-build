from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from libmpv_build import cli
from libmpv_build.cli import main
from libmpv_build.locks import file_lock


class CliPackageTests(unittest.TestCase):
    def test_build_selects_targets_and_accepts_mpv_commit(self) -> None:
        with (
            mock.patch("libmpv_build.cli.platform.system", return_value="Linux"),
            mock.patch("libmpv_build.cli.load_lock"),
            mock.patch("libmpv_build.cli.build_targets", return_value=[]) as build,
        ):
            self.assertEqual(main(["build", "--all"]), 0)
            self.assertEqual(
                build.call_args.args[1],
                ["android-arm64-v8a", "android-x86_64", "windows-x64", "linux-x64"],
            )
            self.assertEqual(main(["build", "--target", "linux-x64"]), 0)
            self.assertEqual(build.call_args.args[1], ["linux-x64"])
            self.assertIsNone(build.call_args.kwargs["mpv_commit"])
            pinned = "a" * 40
            self.assertEqual(
                main(["build", "--target", "linux-x64", "--mpv-commit", pinned]),
                0,
            )
            self.assertEqual(build.call_args.kwargs["mpv_commit"], pinned)

    def test_container_image_command_builds_the_local_image(self) -> None:
        with (
            contextlib.redirect_stdout(io.StringIO()) as output,
            mock.patch.dict(os.environ, {"LIBMPV_BUILD_CONTAINER": ""}),
            mock.patch(
                "libmpv_build.cli.build_container_image", return_value="libmpv-build:test"
            ),
            mock.patch("libmpv_build.cli.load_lock"),
        ):
            self.assertEqual(main(["container-image"]), 0)
        self.assertIn("libmpv-build:test", output.getvalue())

    def test_update_forwards_mpv_commit_and_revision_flags(self) -> None:
        with (
            contextlib.redirect_stdout(io.StringIO()),
            mock.patch("libmpv_build.cli.run_update", return_value={}) as upd,
        ):
            self.assertEqual(
                main(["update", "--write", "--mpv-commit", "deadbeef", "--revision", "4"]),
                0,
            )
        self.assertEqual(upd.call_args.kwargs["mpv_commit"], "deadbeef")
        self.assertEqual(upd.call_args.kwargs["revision"], 4)

    def test_host_verify_maps_project_path_into_container(self) -> None:
        artifact = cli.ROOT / "dist" / "runtime.zip"
        with (
            mock.patch.dict(os.environ, {"LIBMPV_BUILD_CONTAINER": ""}),
            mock.patch.object(cli, "load_lock") as load,
            mock.patch.object(cli, "run_container_command") as run,
            mock.patch.object(cli, "verify_path") as verify,
        ):
            self.assertEqual(
                main(["verify", "--target", "linux-x64", "--path", str(artifact)]), 0
            )
        run.assert_called_once_with(
            load.return_value,
            ["verify", "--target", "linux-x64", "--path", "/workspace/dist/runtime.zip"],
            mounts=[],
        )
        verify.assert_not_called()

    def test_host_verify_mounts_external_file_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            artifact = Path(td) / "runtime.zip"
            artifact.touch()
            with (
                mock.patch.dict(os.environ, {"LIBMPV_BUILD_CONTAINER": ""}),
                mock.patch.object(cli, "load_lock"),
                mock.patch.object(cli, "run_container_command") as run,
            ):
                self.assertEqual(
                    main(["verify", "--target", "windows-x64", "--path", str(artifact)]), 0
                )
            self.assertEqual(run.call_args.kwargs["mounts"], [(artifact.resolve(), True)])
            self.assertEqual(run.call_args.args[1][-1], str(artifact.resolve()))

    def test_container_verify_always_runs_linux_smoke(self) -> None:
        for target in ("linux-x64", "windows-x64", "android-arm64-v8a"):
            with (
                self.subTest(target=target),
                mock.patch.dict(os.environ, {"LIBMPV_BUILD_CONTAINER": "1"}),
                mock.patch.object(cli, "verify_path", return_value={}) as verify,
                mock.patch.object(cli, "run_container_command") as run,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(
                    main(["verify", "--target", target, "--path", "runtime.zip"]), 0
                )
            verify.assert_called_once_with(
                target, Path("runtime.zip"), run_smoke=target == "linux-x64"
            )
            run.assert_not_called()

    def test_host_package_mounts_external_prefix_and_new_output(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            external = Path(td).resolve()
            prefix = external / "prefix"
            prefix.mkdir()
            output = external / "new" / "dist"
            strip = prefix / "tools" / "llvm-strip"
            strip.parent.mkdir()
            strip.touch()
            with (
                mock.patch.dict(os.environ, {"LIBMPV_BUILD_CONTAINER": ""}),
                mock.patch.object(cli, "load_lock"),
                mock.patch.object(cli, "run_container_command") as run,
                mock.patch.object(cli, "package_target") as package,
            ):
                self.assertEqual(
                    main([
                        "package", "--target", "windows-x64", "--prefix", str(prefix),
                        "--output", str(output), "--strip", str(strip),
                    ]), 0
                )
            self.assertEqual(run.call_args.args[1], [
                "package", "--target", "windows-x64", "--prefix", str(prefix),
                "--output", str(output), "--strip", str(strip),
            ])
            self.assertEqual(run.call_args.kwargs["mounts"], [
                (prefix, True), (external, False), (strip, True),
            ])
            package.assert_not_called()

    def test_container_package_uses_target_lock(self) -> None:
        with (
            mock.patch.dict(os.environ, {"LIBMPV_BUILD_CONTAINER": "1"}),
            mock.patch.object(cli, "target_lock") as lock,
            mock.patch.object(cli, "package_target", return_value={}) as package,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(
                main(["package", "--target", "linux-x64", "--prefix", "build/prefix"]), 0
            )
        lock.assert_called_once_with(cli.ROOT / "build", "linux-x64")
        package.assert_called_once_with(
            "linux-x64", Path("build/prefix"), cli.ROOT / "dist", "llvm-strip"
        )

    def test_release_notes_with_explicit_mpv_commit_compares_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lock_path = root / "dependencies.json"
            lock_path.write_text(
                json.dumps({"commit": "a" * 40, "revision": 3, "dependencies": {}}),
                encoding="utf-8",
            )
            sums_path = root / "SHA256SUMS"
            sums_path.write_text(
                "0" * 64 + "  libmpv-1234567-r1-linux-x64.zip\n", encoding="utf-8"
            )
            with (
                contextlib.redirect_stdout(io.StringIO()) as output,
                mock.patch(
                    "libmpv_build.cli.resolve_baseline_lock", return_value=(None, None)
                ) as baseline_lookup,
            ):
                self.assertEqual(
                    main(
                        [
                            "release-notes",
                            "--lock",
                            str(lock_path),
                            "--sums",
                            str(sums_path),
                            "--tag",
                            "1234567-r1",
                            "--commit",
                            "deadbeef",
                            "--mpv-commit",
                            "1234567890abcdef" * 2 + "12345678",
                        ]
                    ),
                    0,
                )
            baseline_lookup.assert_called_once_with(None, current_tag="1234567-r1")
            text = output.getvalue()
            self.assertIn("Release `1234567-r1`", text)
            self.assertIn("1234567890ab", text)
            self.assertIn("libmpv-1234567-r1-linux-x64.zip", text)

    def test_release_notes_reads_uploaded_build_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            locked = {"commit": "a" * 40, "dependencies": {}}
            lock_path = root / "dependencies.json"
            lock_path.write_text(json.dumps(locked), encoding="utf-8")
            build_info = root / "build-info.json"
            build_info.write_text(json.dumps({
                "target": "linux-x64",
                "artifactId": "aaaaaaa-r1",
                "sourceSnapshot": {
                    **locked,
                    "dependencies": {
                        "ffmpeg": {"version": "actual-build-version", "commit": "b" * 40},
                    },
                },
            }), encoding="utf-8")
            with (
                contextlib.redirect_stdout(io.StringIO()) as output,
                mock.patch("libmpv_build.cli.resolve_baseline_lock", return_value=(None, None)),
            ):
                self.assertEqual(main([
                    "release-notes", "--lock", str(lock_path),
                    "--sums", str(root / "absent-sums"),
                    "--tag", "aaaaaaa-r1", "--build-info", str(build_info),
                ]), 0)
            self.assertIn("actual-build-version", output.getvalue())
            self.assertIn("## linux-x64", output.getvalue())


class LockSafetyTests(unittest.TestCase):
    def test_symlinked_lock_cannot_truncate_another_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            protected = root / "dependencies.json"
            protected.write_bytes(b"existing dependency snapshot")
            path = root / "update.lock"
            path.symlink_to(protected)
            with self.assertRaises(OSError), file_lock(path):
                self.fail("Symbolic link was opened as a lock")
            self.assertEqual(protected.read_bytes(), b"existing dependency snapshot")


if __name__ == "__main__":
    unittest.main()
