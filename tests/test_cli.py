from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from libmpv_build.cli import main
from libmpv_build.locks import file_lock


class CliPackageTests(unittest.TestCase):
    def test_build_forwards_all_or_single_target_selection(self) -> None:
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

    def test_container_image_command_builds_the_local_image(self) -> None:
        with (
            contextlib.redirect_stdout(io.StringIO()) as output,
            mock.patch(
                "libmpv_build.cli.build_container_image", return_value="libmpv-build:test"
            ),
            mock.patch("libmpv_build.cli.ROOT", Path("/tmp/libmpv-build-test-root")),
            mock.patch("libmpv_build.cli.load_lock") as load_lock,
        ):
            self.assertEqual(main(["container-image"]), 0)
        load_lock.assert_called_once()
        self.assertIn("libmpv-build:test", output.getvalue())

    def test_build_forwards_image_reuse_option(self) -> None:
        with (
            mock.patch("libmpv_build.cli.platform.system", return_value="Linux"),
            mock.patch("libmpv_build.cli.load_lock"),
            mock.patch("libmpv_build.cli.build_targets", return_value=[]) as build,
        ):
            main(
                [
                    "build",
                    "--target",
                    "linux-x64",
                    "--reuse-container-image",
                ]
            )
        self.assertTrue(build.call_args.kwargs["reuse_container_image"])

    def test_build_defaults_to_latest_master_and_forwards_mpv_commit(self) -> None:
        with (
            contextlib.redirect_stdout(io.StringIO()),
            mock.patch("libmpv_build.cli.platform.system", return_value="Linux"),
            mock.patch("libmpv_build.cli.load_lock") as load_lock,
            mock.patch("libmpv_build.cli.build_targets", return_value=[]) as build,
        ):
            self.assertEqual(main(["build", "--target", "linux-x64"]), 0)
            self.assertIsNone(build.call_args.kwargs["mpv_commit"])

            pinned = "a" * 40
            self.assertEqual(
                main(["build", "--target", "linux-x64", "--mpv-commit", pinned]),
                0,
            )
            self.assertEqual(build.call_args.kwargs["mpv_commit"], pinned)
        self.assertEqual(load_lock.call_count, 2)

    def test_update_forwards_mpv_commit_flag(self) -> None:
        with (
            contextlib.redirect_stdout(io.StringIO()),
            mock.patch("libmpv_build.cli.run_update", return_value={}) as upd,
        ):
            self.assertEqual(
                main(["update", "--write", "--mpv-commit", "deadbeef"]),
                0,
            )
        self.assertEqual(upd.call_args.kwargs["mpv_commit"], "deadbeef")

    def test_release_notes_with_explicit_mpv_commit_skips_baseline_lookup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lock_path = root / "dependencies.json"
            lock_path.write_text(
                (Path(__file__).parents[1] / "dependencies.json").read_text(
                    encoding="utf-8"
                ),
                encoding="utf-8",
            )
            sums_path = root / "SHA256SUMS"
            sums_path.write_text(
                "0" * 64 + "  libmpv-1234567-linux-x64.zip\n", encoding="utf-8"
            )
            with (
                contextlib.redirect_stdout(io.StringIO()) as output,
                mock.patch(
                    "libmpv_build.cli.resolve_baseline_lock"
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
                            "mpv-1234567",
                            "--commit",
                            "deadbeef",
                            "--mpv-commit",
                            "1234567890abcdef" * 2 + "12345678",
                        ]
                    ),
                    0,
                )
            baseline_lookup.assert_not_called()
            text = output.getvalue()
            self.assertIn("Release `mpv-1234567`", text)
            self.assertIn("1234567890ab", text)
            self.assertIn("libmpv-1234567-linux-x64.zip", text)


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
