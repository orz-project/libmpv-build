from __future__ import annotations

import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from libmpv_build.builder import TargetBuilder, build_targets
from libmpv_build.config import TARGETS, load_lock, load_profiles


class ParallelBuilderTests(unittest.TestCase):
    def test_build_metadata_records_actual_dependencies_for_each_target(self) -> None:
        lock = load_lock()
        profiles = load_profiles()
        for target in ("linux-x64", "windows-x64", "android-arm64-v8a"):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                (root / "dependencies.json").write_text(json.dumps(lock.raw))
                builder = TargetBuilder(lock, profiles[target], jobs=1, root=root)
                with (
                    mock.patch.dict(os.environ, {"LIBMPV_BUILD_CONTAINER": "1"}),
                    mock.patch("libmpv_build.builder._validate_loaded_build_config"),
                    mock.patch("libmpv_build.builder._build_inputs_snapshot", return_value={}),
                    mock.patch("libmpv_build.builder._delivery_inputs_snapshot", return_value={}),
                    mock.patch("libmpv_build.builder.load_profiles", return_value=profiles),
                    mock.patch("libmpv_build.builder.prepare_toolchain", return_value=SimpleNamespace(
                        compiler_version="clang fixture", strip="llvm-strip",
                    )),
                    mock.patch("libmpv_build.builder.write_toolchain_files"),
                    mock.patch("libmpv_build.builder.resolve_build_order", return_value=["mpv"]),
                    mock.patch("libmpv_build.builder.dependency_identity", return_value="mpv-id"),
                    mock.patch("libmpv_build.builder._stage_is_valid", return_value=True),
                    mock.patch("libmpv_build.builder.assemble_prefix", side_effect=lambda stages, prefix: prefix.mkdir(parents=True)),
                    mock.patch("libmpv_build.builder.capture_cmd", return_value="tool fixture"),
                    mock.patch("libmpv_build.builder.package_target"),
                ):
                    builder.build()
                metadata = json.loads((builder.prefix / "build-info.json").read_text())
                snapshot = metadata["sourceSnapshot"]
                self.assertEqual(snapshot["commit"], lock.commit)
                self.assertEqual(snapshot["dependencies"], lock.dependency_dicts_for_target(target))
                self.assertEqual(set(snapshot["toolchains"]), {"linux", profiles[target].system})

    def test_container_build_uses_its_cpu_budget_for_the_selected_targets(self) -> None:
        lock = load_lock()
        effective_lock = replace(lock, commit="c" * 40, revision=1, short_commit="ccccccc")
        profiles = load_profiles()
        selections = [[target] for target in TARGETS] + [list(TARGETS)]
        for targets in selections:
            with self.subTest(targets=targets), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                with (
                    mock.patch.dict(os.environ, {"LIBMPV_BUILD_CONTAINER": "1"}),
                    mock.patch(
                        "libmpv_build.builder.available_cpu_count", return_value=24
                    ) as cpus,
                    mock.patch(
                        "libmpv_build.builder.resolve_upstream_sources",
                        return_value=effective_lock,
                    ) as resolve,
                    mock.patch(
                        "libmpv_build.builder.load_profiles", return_value=profiles
                    ),
                    mock.patch("libmpv_build.builder.TargetBuilder") as target_builder,
                    mock.patch("libmpv_build.builder.run_in_container") as run,
                    mock.patch("libmpv_build.builder.clean_dist") as clean,
                ):
                    receipts = build_targets(
                        lock,
                        targets,
                        ndk="/sdk/ndk",
                        toolchain="/sdk/mingw",
                        verify_cache=True,
                        mpv_commit="c" * 40,
                        root=root,
                    )
                cpus.assert_called_once_with()
                resolve.assert_called_once_with(
                    lock, root / ".cache", mpv_commit="c" * 40
                )
                run.assert_not_called()
                clean.assert_called_once_with(
                    root / "dist", effective_lock.artifact_id, targets
                )
                self.assertEqual(len(receipts), len(targets))
                self.assertEqual(target_builder.call_count, len(targets))
                for target, call in zip(targets, target_builder.call_args_list):
                    self.assertEqual(call.args, (effective_lock, profiles[target]))
                    self.assertEqual(call.kwargs["jobs"], 24)
                    self.assertEqual(call.kwargs["ndk"], "/sdk/ndk")
                    self.assertEqual(call.kwargs["toolchain"], "/sdk/mingw")
                    self.assertTrue(call.kwargs["verify_cache"])
                    self.assertEqual(call.kwargs["base_lock_raw"], lock.raw)

    def test_host_build_starts_the_container_before_resolving_build_inputs(self) -> None:
        lock = load_lock()
        selections = [[target] for target in TARGETS] + [list(TARGETS)]
        for targets in selections:
            with self.subTest(targets=targets), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                with (
                    mock.patch.dict(os.environ, {"LIBMPV_BUILD_CONTAINER": ""}),
                    mock.patch("libmpv_build.builder.available_cpu_count") as cpus,
                    mock.patch("libmpv_build.builder.run_in_container") as run,
                    mock.patch("libmpv_build.builder.resolve_upstream_sources") as resolve,
                    mock.patch("libmpv_build.builder.TargetBuilder") as target_builder,
                    mock.patch("libmpv_build.builder.clean_dist") as clean,
                ):
                    self.assertEqual(
                        build_targets(
                            lock,
                            targets,
                            ndk="/sdk/ndk",
                            toolchain="/sdk/mingw",
                            verify_cache=True,
                            mpv_commit="c" * 40,
                            root=root,
                        ),
                        [],
                    )
                run.assert_called_once_with(
                    lock,
                    targets,
                    build_all=(len(targets) == len(TARGETS)),
                    ndk="/sdk/ndk",
                    toolchain="/sdk/mingw",
                    verify_cache=True,
                    mpv_commit="c" * 40,
                    root=root,
                )
                cpus.assert_not_called()
                resolve.assert_not_called()
                target_builder.assert_not_called()
                clean.assert_not_called()
                self.assertFalse((root / "build").exists())

    def test_direct_target_build_requires_container_before_creating_outputs(self) -> None:
        lock = load_lock()
        profiles = load_profiles()
        for target in TARGETS:
            with self.subTest(target=target), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                builder = TargetBuilder(lock, profiles[target], jobs=1, root=root)
                with (
                    mock.patch.dict(os.environ, {"LIBMPV_BUILD_CONTAINER": ""}),
                    mock.patch("libmpv_build.builder.prepare_toolchain") as prepare,
                    self.assertRaisesRegex(RuntimeError, "requires.*build container"),
                ):
                    builder.build()
                prepare.assert_not_called()
                self.assertFalse((root / "build").exists())

    def test_all_targets_forward_the_build_budget_to_their_toolchain(self) -> None:
        lock = load_lock()
        profiles = load_profiles()
        for target in TARGETS:
            with self.subTest(target=target), tempfile.TemporaryDirectory() as td:
                builder = TargetBuilder(lock, profiles[target], jobs=16, root=Path(td))
                with (
                    mock.patch.dict(os.environ, {"LIBMPV_BUILD_CONTAINER": "1"}),
                    mock.patch("libmpv_build.builder._validate_loaded_build_config"),
                    mock.patch(
                        "libmpv_build.builder._build_inputs_snapshot", return_value={}
                    ),
                    mock.patch("libmpv_build.builder.prepare_toolchain") as prepare,
                    mock.patch(
                        "libmpv_build.builder.write_toolchain_files",
                        side_effect=RuntimeError("stop before dependency compilation"),
                    ),
                    self.assertRaisesRegex(
                        RuntimeError, "stop before dependency compilation"
                    ),
                ):
                    builder.build()
                self.assertEqual(prepare.call_args.kwargs["jobs"], 16)
                self.assertEqual(prepare.call_args.args[1], profiles[target])


if __name__ == "__main__":
    unittest.main()
