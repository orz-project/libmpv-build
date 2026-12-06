from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from unittest import mock

from libmpv_build.builder import (
    STAGE_COMPLETE,
    TargetBuilder,
    _stage_is_valid,
    assemble_prefix,
    build_container_image,
    build_targets,
    container_image_identity,
    resolve_upstream_sources,
    run_container_command,
    run_in_container,
)
from libmpv_build.config import load_lock, load_profiles
from libmpv_build.fs import capture_tree_manifest, sha256_file
from libmpv_build.recipes import dependency_identity
from libmpv_build.runners import extract_staged_prefix, run_cmake, write_toolchain_files
from libmpv_build.toolchains import (
    ToolchainContext,
    _max_source_date_epoch,
    resolve_android_ndk,
    restore_toolchain_archive,
)


class BuilderTests(unittest.TestCase):
    def test_container_image_identity_tracks_dockerfile_and_linux_image_only(
        self,
    ) -> None:
        lock = load_lock()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dockerfile = root / "Dockerfile"
            dockerfile.write_text("FROM ubuntu:26.04\n")
            fixed_identity, fixed_image = container_image_identity(
                lock, root, now=datetime(2026, 12, 3, 17, 30)
            )
            self.assertEqual(fixed_image, "libmpv-build:local-202612031730")
            base_identity, base_image = container_image_identity(lock, root)
            self.assertEqual(base_identity, fixed_identity)
            self.assertRegex(base_image, r"^libmpv-build:local-\d{12}$")

            updated = json.loads(json.dumps(lock.raw))
            updated["commit"] = "a" * 40
            path = root / "dependencies.json"
            path.write_text(json.dumps(updated))
            self.assertEqual(
                container_image_identity(load_lock(path), root)[0], base_identity
            )

            dockerfile.write_text("FROM ubuntu:26.04\nRUN echo changed\n")
            self.assertNotEqual(
                container_image_identity(lock, root)[0], base_identity
            )
            dockerfile.write_text("FROM ubuntu:26.04\n")
            updated["toolchains"]["linux"]["image"] = "ubuntu:26.04@sha256:" + "a" * 64
            path.write_text(json.dumps(updated))
            self.assertNotEqual(
                container_image_identity(load_lock(path), root)[0], base_identity
            )

    def test_container_image_is_created_only_when_no_matching_inputs_exist(self) -> None:
        lock = load_lock()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dockerfile = root / "Dockerfile"
            original = "FROM ubuntu:26.04\n"
            dockerfile.write_text(original)
            images: dict[str, str] = {}

            def query(command, **kwargs):
                self.assertEqual(command[:3], ["docker", "image", "ls"])
                label = command[command.index("--filter") + 1]
                identity = label.removeprefix("label=org.libmpv-build.identity=")
                return "\n".join(
                    image for image, value in images.items() if value == identity
                )

            def build(command, **kwargs):
                self.assertEqual(command[:2], ["docker", "build"])
                image = command[command.index("-t") + 1]
                label = command[command.index("--label") + 1]
                images[image] = label.removeprefix("org.libmpv-build.identity=")

            updated = json.loads(json.dumps(lock.raw))
            updated["commit"] = "a" * 40
            path = root / "dependencies.json"
            path.write_text(json.dumps(updated))
            source_changed = load_lock(path)
            updated["toolchains"]["linux"]["image"] = "ubuntu:26.04@sha256:" + "a" * 64
            path.write_text(json.dumps(updated))
            base_changed = load_lock(path)

            with (
                mock.patch("libmpv_build.builder.require_executable"),
                mock.patch("libmpv_build.builder.datetime") as clock,
                mock.patch("libmpv_build.builder.capture_cmd", side_effect=query),
                mock.patch("libmpv_build.builder.run_cmd", side_effect=build) as run,
            ):
                for minute, candidate, contents, expected_minute, builds in (
                    (19, lock, original, 19, 1),
                    (21, lock, original, 19, 1),
                    (22, source_changed, original, 19, 1),
                    (23, lock, original + "RUN echo changed\n", 23, 2),
                    (28, base_changed, original, 28, 3),
                    (30, lock, original, 19, 3),
                ):
                    with self.subTest(minute=minute):
                        clock.now.return_value.astimezone.return_value = datetime(
                            2026, 12, 3, 17, minute
                        )
                        dockerfile.write_text(contents)
                        self.assertEqual(
                            build_container_image(candidate, root=root),
                            f"libmpv-build:local-2026120317{expected_minute:02d}",
                        )
                        self.assertEqual(run.call_count, builds)
                self.assertEqual(len(images), 3)
                self.assertIn(
                    f"UBUNTU_IMAGE={base_changed.toolchains['linux'].raw['image']}",
                    run.call_args.args[0],
                )

    def test_container_image_reuses_latest_timestamp_tag(self) -> None:
        lock = load_lock()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "Dockerfile").write_text("FROM ubuntu:26.04\n")
            with (
                mock.patch("libmpv_build.builder.require_executable"),
                mock.patch(
                    "libmpv_build.builder.capture_cmd",
                    return_value=(
                        "libmpv-build:local-202612020100\n"
                        "libmpv-build:local-202612031730\n"
                    ),
                ),
                mock.patch("libmpv_build.builder.run_cmd") as run,
            ):
                self.assertEqual(
                    build_container_image(lock, root=root),
                    "libmpv-build:local-202612031730",
                )
            run.assert_not_called()

    def test_container_command_maps_paths_and_preserves_mount_access(self) -> None:
        lock = load_lock()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "project"
            root.mkdir()
            external = Path(td) / "external source"
            external.mkdir()
            internal = root / "sdk/ndk"
            internal.mkdir(parents=True)
            with (
                mock.patch(
                    "libmpv_build.builder.build_container_image",
                    return_value="libmpv-build:test",
                ),
                mock.patch("libmpv_build.builder.run_cmd") as run,
            ):
                run_container_command(
                    lock,
                    ["verify", "--target", "linux-x64", "--path", str(external / "mpv.zip")],
                    mounts=[(external, True), (internal, True), (Path(td) / "output", False)],
                    root=root,
                )
            run.assert_called_once()
            command = run.call_args.args[0]
            self.assertEqual(command[:3], ["docker", "run", "--rm"])
            self.assertIn(f"{root}:/workspace", command)
            self.assertIn(f"{external}:{external}:ro", command)
            self.assertIn(f"{internal}:/workspace/sdk/ndk:ro", command)
            self.assertIn(f"{Path(td) / 'output'}:{Path(td) / 'output'}", command)
            self.assertIn("HOME=/tmp", command)
            self.assertEqual(command[command.index("--workdir") + 1], "/workspace")
            self.assertEqual(
                command[command.index("libmpv-build:test") + 1:],
                ["verify", "--target", "linux-x64", "--path", str(external / "mpv.zip")],
            )

    def test_container_mounts_merge_write_access_and_order_parent_before_child(self) -> None:
        lock = load_lock()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "project"
            root.mkdir()
            external = Path(td) / "prefix"
            external.mkdir()
            child = external / "output"
            child.mkdir()
            with (
                mock.patch(
                    "libmpv_build.builder.build_container_image",
                    return_value="libmpv-build:test",
                ),
                mock.patch("libmpv_build.builder.run_cmd") as run,
                mock.patch.dict(os.environ, {"SOURCE_DATE_EPOCH": "1767225600"}),
            ):
                run_container_command(
                    lock,
                    ["package"],
                    mounts=[(child, True), (external, False), (external, True), (root, True)],
                    root=root,
                )
            command = run.call_args.args[0]
            self.assertEqual(command.count(f"{root}:/workspace"), 1)
            self.assertEqual(command.count(f"{external}:{external}"), 1)
            self.assertNotIn(f"{external}:{external}:ro", command)
            self.assertLess(
                command.index(f"{external}:{external}"),
                command.index(f"{child}:{child}:ro"),
            )
            self.assertIn("SOURCE_DATE_EPOCH=1767225600", command)

    def test_build_container_command_includes_build_entrypoint(self) -> None:
        lock = load_lock()
        with (
            mock.patch("libmpv_build.builder.find_local_android_ndk", return_value=None),
            mock.patch("libmpv_build.builder.run_container_command") as run,
        ):
            run_in_container(
                lock,
                ["linux-x64"],
                build_all=False,
                ndk=None,
                toolchain=None,
                verify_cache=True,
            )
        self.assertEqual(
            run.call_args.args[1],
            ["build", "--target", "linux-x64", "--verify-cache"],
        )

    def test_container_image_query_failures_do_not_trigger_builds(self) -> None:
        lock = load_lock()
        failure = subprocess.CalledProcessError(1, ["docker"])
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "Dockerfile").write_text("FROM ubuntu:26.04\n")
            with (
                mock.patch("libmpv_build.builder.require_executable"),
                mock.patch(
                    "libmpv_build.builder.capture_cmd", side_effect=failure
                ),
                mock.patch("libmpv_build.builder.run_cmd") as run,
                self.assertRaisesRegex(RuntimeError, "Could not query local container images"),
            ):
                build_container_image(lock, root=root)
            run.assert_not_called()

    def test_source_date_epoch_compares_instants_across_timezones(self) -> None:
        lock = load_lock()
        expected = str(
            int(datetime.fromisoformat("2026-01-02T07:00:00+00:00").timestamp())
        )
        for first_date, second_date in (
            ("2026-01-01T23:00:00-08:00", "2026-01-02T01:00:00+01:00"),
            ("2026-01-02T07:00:00Z", "2026-01-02T08:00:00+01:00"),
            ("2026-01-02T07:00:00Z", "2026-01-02T01:00:00+01:00"),
            ("2026-01-02T00:00:00Z", "2026-01-01T23:00:00-08:00"),
        ):
            with self.subTest(first=first_date, second=second_date):
                first = replace(lock.dependencies["mpv"], date=first_date)
                second = replace(lock.dependencies["zlib-ng"], date=second_date)
                candidate = replace(lock, dependencies={"mpv": first, "zlib-ng": second})
                self.assertEqual(_max_source_date_epoch(candidate), expected)

    def test_dependency_identity_tracks_process_execution_helper_changes(self) -> None:
        lock = load_lock()
        profile = load_profiles()["linux-x64"]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            shutil.copytree(
                Path(__file__).parents[1] / "libmpv_build", root / "libmpv_build"
            )
            shutil.copy2(
                Path(__file__).parents[1] / "build-config.json",
                root / "build-config.json",
            )
            shutil.copy2(Path(__file__).parents[1] / "Dockerfile", root / "Dockerfile")

            def identity(name: str = "zlib-ng", jobs: int = 1, upstream: dict[str, str] | None = None) -> str:
                return dependency_identity(
                    name,
                    lock=lock,
                    profile=profile,
                    jobs=jobs,
                    compiler_version="clang fixture",
                    upstream_ids=upstream or {},
                    root=root,
                )

            original = identity()
            self.assertEqual(original, identity(jobs=16))
            mpv_upstream = {
                dep: "stable" for dep in ("zlib-ng", "libass", "libplacebo", "ffmpeg", "uchardet", "nv-codec-headers", "wayland", "wayland-protocols")
            }
            self.assertNotEqual(
                identity("mpv", jobs=1, upstream=mpv_upstream),
                identity("mpv", jobs=16, upstream=mpv_upstream),
            )
            for filename in ("process.py", "parallelism.py"):
                with self.subTest(filename=filename):
                    helper = root / "libmpv_build" / filename
                    original_source = helper.read_text(encoding="utf-8")
                    helper.write_text(
                        original_source + "\n# changed build policy\n", encoding="utf-8"
                    )
                    self.assertNotEqual(original, identity())
                    helper.write_text(original_source, encoding="utf-8")

    def test_android_cmake_toolchain_declares_android_platform_and_api(self) -> None:
        profile = load_profiles()["android-arm64-v8a"]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tc = ToolchainContext(
                jobs=1,
                profile=profile,
                toolroot=root / "ndk",
                prefix=root / "prefix",
                cc="aarch64-linux-android28-clang",
                cxx="aarch64-linux-android28-clang++",
                ar="llvm-ar",
                ranlib="llvm-ranlib",
                nm="llvm-nm",
                strip="llvm-strip",
                objcopy="llvm-objcopy",
                windres=None,
                compiler_version="clang fixture",
                cflags=[],
                cxxflags=[],
                ldflags=[],
                env={},
            )
            with mock.patch(
                "libmpv_build.runners.require_executable", side_effect=lambda name: name
            ):
                _, _, cmake_file = write_toolchain_files(tc, root)
            cmake = cmake_file.read_text(encoding="utf-8")
            self.assertIn('set(CMAKE_SYSTEM_NAME "Android")', cmake)
            self.assertIn('set(CMAKE_SYSTEM_VERSION "28")', cmake)

    def test_cross_native_file_uses_system_host_compilers(
        self,
    ) -> None:
        profile = load_profiles()["android-arm64-v8a"]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tc = ToolchainContext(
                jobs=1,
                profile=profile,
                toolroot=root / "ndk",
                prefix=root / "prefix",
                cc="aarch64-linux-android28-clang",
                cxx="aarch64-linux-android28-clang++",
                ar="llvm-ar",
                ranlib="llvm-ranlib",
                nm="llvm-nm",
                strip="llvm-strip",
                objcopy="llvm-objcopy",
                windres=None,
                compiler_version="clang fixture",
                cflags=[],
                cxxflags=[],
                ldflags=[],
                env={},
            )
            with mock.patch(
                "libmpv_build.runners.require_executable", side_effect=lambda name: name
            ):
                _, native_file, _ = write_toolchain_files(tc, root)
            native = native_file.read_text(encoding="utf-8")
            self.assertIn("c = 'clang'", native)
            self.assertIn("cpp = 'clang++'", native)
            self.assertIn("-fuse-ld=lld", native)
            self.assertIn("ar = 'llvm-ar'", native)

    def test_toolchain_context_tiered_flags_and_full_lto_files(self) -> None:
        profile = load_profiles()["linux-x64"]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tc = ToolchainContext(
                jobs=1,
                profile=profile,
                toolroot=None,
                prefix=root / "prefix",
                cc="clang-21",
                cxx="clang++-21",
                ar="llvm-ar-21",
                ranlib="llvm-ranlib-21",
                nm="llvm-nm-21",
                strip="llvm-strip-21",
                objcopy="llvm-objcopy-21",
                windres=None,
                compiler_version="clang 21",
                cflags=["-Oz", "-march=x86-64-v2", "-flto=full", "-fvisibility=hidden"],
                cxxflags=[
                    "-Oz",
                    "-march=x86-64-v2",
                    "-flto=full",
                    "-fvisibility=hidden",
                    "-fvisibility-inlines-hidden",
                ],
                ldflags=["-fuse-ld=lld-21", "-flto=full", "-Wl,--lto-O2"],
                env={"CFLAGS": "-Oz", "CXXFLAGS": "-Oz"},
            )
            self.assertEqual(tc.cflags_for("O3")[0], "-O3")
            self.assertNotIn("-Oz", tc.cflags_for("O3"))
            self.assertNotIn(
                "-fvisibility=hidden", tc.cflags_for("O2", hidden_visibility=False)
            )
            self.assertNotIn(
                "-fvisibility-inlines-hidden",
                tc.cxxflags_for("O2", hidden_visibility=False),
            )
            with mock.patch(
                "libmpv_build.runners.require_executable", side_effect=lambda name: name
            ):
                cross_file, native_file, cmake_file = write_toolchain_files(tc, root)
            cross = cross_file.read_text(encoding="utf-8")
            native = native_file.read_text(encoding="utf-8")
            cmake = cmake_file.read_text(encoding="utf-8")
            self.assertIn("b_lto = false", cross)
            self.assertNotIn("b_lto_mode", cross)
            self.assertIn("-flto=full", cross)
            self.assertIn("buildtype = 'custom'", cross)
            self.assertNotIn("debug =", cross)
            self.assertNotIn("optimization =", cross)
            self.assertIn(f"-L{root / 'prefix' / 'lib'}", cross)
            self.assertIn("c = 'clang'", native)
            self.assertIn("-fuse-ld=lld", native)
            self.assertIn("-flto=full", cmake)
            self.assertNotIn("-Oz", cmake)

    def test_cmake_extra_cxxflags_follow_platform_initial_flags(self) -> None:
        profile = load_profiles()["android-arm64-v8a"]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tc = ToolchainContext(
                jobs=1,
                profile=profile,
                toolroot=root / "ndk",
                prefix=root / "prefix",
                cc="aarch64-linux-android28-clang",
                cxx="aarch64-linux-android28-clang++",
                ar="llvm-ar",
                ranlib="llvm-ranlib",
                nm="llvm-nm",
                strip="llvm-strip",
                objcopy="llvm-objcopy",
                windres=None,
                compiler_version="clang fixture",
                cflags=["-Oz", "-march=armv8-a", "-flto=full"],
                cxxflags=["-Oz", "-march=armv8-a", "-flto=full"],
                ldflags=[],
                env={},
            )
            with mock.patch("libmpv_build.runners.run_cmd") as run:
                run_cmake(
                    tc,
                    root,
                    root / "source",
                    root / "build",
                    root / "destdir",
                    1,
                    extra_cxxflags=("-fno-exceptions", "-fno-rtti"),
                )
            configure = run.call_args_list[0].args[0]
            cxx_init = next(
                argument
                for argument in configure
                if isinstance(argument, str)
                and argument.startswith("-DCMAKE_CXX_FLAGS_INIT=")
            )
            cxx_minsize = next(
                argument
                for argument in configure
                if isinstance(argument, str)
                and argument.startswith("-DCMAKE_CXX_FLAGS_MINSIZEREL=")
            )
            self.assertNotIn("-fno-exceptions", cxx_init)
            self.assertNotIn("-fno-rtti", cxx_init)
            self.assertEqual(
                cxx_minsize,
                "-DCMAKE_CXX_FLAGS_MINSIZEREL=-fno-exceptions -fno-rtti -DNDEBUG",
            )
            self.assertIn("-Oz", cxx_init)
            self.assertIn("-flto=full", cxx_init)

    def test_stage_cache_rejects_missing_or_changed_outputs_and_strict_tampering(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            stage = Path(td)
            output = stage / "lib.a"
            output.write_bytes(b"archive")
            original = output.stat()
            marker = {
                "dependency": "library",
                "identity": "identity",
                "manifest": capture_tree_manifest(stage),
                "hashes": {"lib.a": sha256_file(output)},
            }
            (stage / STAGE_COMPLETE).write_text(json.dumps(marker), encoding="utf-8")
            self.assertTrue(_stage_is_valid(stage, "library", "identity", strict=False))
            self.assertTrue(_stage_is_valid(stage, "library", "identity", strict=True))
            output.write_bytes(b"changed")
            os.utime(output, ns=(original.st_atime_ns, original.st_mtime_ns))
            self.assertTrue(_stage_is_valid(stage, "library", "identity", strict=False))
            self.assertFalse(_stage_is_valid(stage, "library", "identity", strict=True))
            output.unlink()
            self.assertFalse(
                _stage_is_valid(stage, "library", "identity", strict=False)
            )

    def test_stage_cache_recovers_from_incomplete_or_invalid_markers(self) -> None:
        for marker in ([], {"dependency": "library", "identity": "identity"}):
            with self.subTest(marker=marker), tempfile.TemporaryDirectory() as td:
                stage = Path(td)
                (stage / STAGE_COMPLETE).write_text(
                    json.dumps(marker), encoding="utf-8"
                )
                self.assertFalse(
                    _stage_is_valid(stage, "library", "identity", strict=False)
                )

    def test_missing_stage_or_destdir_fails_without_replacing_good_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prefix = root / "prefix"
            prefix.mkdir()
            (prefix / "old.a").write_bytes(b"old")
            with self.assertRaisesRegex(ValueError, "stage is missing"):
                assemble_prefix([root / "missing"], prefix)
            self.assertEqual((prefix / "old.a").read_bytes(), b"old")
            with self.assertRaisesRegex(RuntimeError, "DESTDIR prefix"):
                extract_staged_prefix(root / "destdir", prefix, root / "stage")

    def test_prefix_later_stage_replaces_files_without_changing_stages(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            first, second, prefix = root / "first", root / "second", root / "prefix"
            for stage in (first, second):
                (stage / "lib").mkdir(parents=True)
            original = first / "lib/library.a"
            replacement = second / "lib/library.a"
            original.write_bytes(b"original")
            replacement.write_bytes(b"replacement")
            assemble_prefix([first, second], prefix)
            copied = prefix / "lib/library.a"
            self.assertEqual(copied.read_bytes(), b"replacement")
            copied.write_bytes(b"prefix write")
            self.assertEqual(original.read_bytes(), b"original")
            self.assertEqual(replacement.read_bytes(), b"replacement")

    def test_prefix_copies_files_with_metadata_and_isolates_writes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            stage, prefix = root / "stage", root / "prefix"
            stage.mkdir()
            library, metadata = stage / "lib.a", stage / "library.pc"
            library.write_bytes(b"immutable library")
            metadata.write_text("prefix=immutable\n", encoding="utf-8")
            library.chmod(0o751)
            metadata.chmod(0o640)
            for source in (library, metadata):
                os.utime(source, ns=(1_700_000_000_000_000_000,) * 2)
            assemble_prefix([stage], prefix)
            for source in (library, metadata):
                copied = prefix / source.name
                self.assertEqual(copied.read_bytes(), source.read_bytes())
                self.assertEqual(copied.stat().st_mode, source.stat().st_mode)
                self.assertEqual(copied.stat().st_mtime_ns, source.stat().st_mtime_ns)
                self.assertNotEqual(copied.stat().st_ino, source.stat().st_ino)
            (prefix / library.name).write_bytes(b"changed prefix library")
            (prefix / metadata.name).write_text("prefix=changed\n", encoding="utf-8")
            self.assertEqual(library.read_bytes(), b"immutable library")
            self.assertEqual(metadata.read_text(encoding="utf-8"), "prefix=immutable\n")

    def test_prefix_copy_failure_keeps_previous_prefix_and_cleans_staging(self) -> None:
        for name in ("library.a", "library.pc"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                stage, prefix = root / "stage", root / "prefix"
                stage.mkdir()
                prefix.mkdir()
                (stage / name).write_bytes(b"immutable")
                (prefix / "old.a").write_bytes(b"previous")
                with (
                    mock.patch(
                        "libmpv_build.builder.shutil.copy2",
                        side_effect=OSError("copy failed"),
                    ),
                    self.assertRaisesRegex(OSError, "copy failed"),
                ):
                    assemble_prefix([stage], prefix)
                self.assertEqual((prefix / "old.a").read_bytes(), b"previous")
                self.assertEqual((stage / name).read_bytes(), b"immutable")
                self.assertFalse(list(root.glob(".prefix-*")))

    def test_toolchain_cache_recovers_from_malformed_markers(self) -> None:
        for invalid_marker in ([], {"schemaVersion": 2}):
            with (
                self.subTest(marker=invalid_marker),
                tempfile.TemporaryDirectory() as td,
            ):
                root = Path(td)
                toolchains = root / "toolchains"
                toolchains.mkdir()
                archive = root / "input.tar.xz"
                with tarfile.open(archive, "w:xz") as package:
                    info = tarfile.TarInfo("tool/file")
                    info.size = 3
                    package.addfile(info, io.BytesIO(b"new"))
                record = {"url": "https://example.com/tool.tar.xz"}
                cache_key = hashlib.sha256(record["url"].encode("utf-8")).hexdigest()
                archive.replace(toolchains / f"{cache_key}.tar.xz")
                stage = toolchains / cache_key
                stage.mkdir()
                invalid_marker = (
                    dict(invalid_marker, cacheKey=cache_key)
                    if isinstance(invalid_marker, dict)
                    else invalid_marker
                )
                (stage / STAGE_COMPLETE).write_text(
                    json.dumps(invalid_marker), encoding="utf-8"
                )
                actual = restore_toolchain_archive(record, root)
                self.assertEqual((actual / "tool/file").read_bytes(), b"new")

    def test_toolchain_cache_reuses_download_and_strictly_restores_changed_outputs(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            archive = root / "input.tar.xz"
            with tarfile.open(archive, "w:xz") as package:
                info = tarfile.TarInfo("tool/file")
                info.size = 3
                package.addfile(info, io.BytesIO(b"new"))
            record = {"url": "https://example.com/tool.tar.xz"}
            with mock.patch(
                "libmpv_build.toolchains.urllib.request.urlopen",
                return_value=io.BytesIO(archive.read_bytes()),
            ) as download:
                cached = restore_toolchain_archive(record, root / "cache")
                output = cached / "tool/file"
                self.assertEqual(output.read_bytes(), b"new")
                self.assertEqual(
                    restore_toolchain_archive(record, root / "cache"), cached
                )
                original = output.stat()
                output.write_bytes(b"bad")
                os.utime(output, ns=(original.st_atime_ns, original.st_mtime_ns))
                self.assertEqual(
                    restore_toolchain_archive(record, root / "cache", verify_cache=True),
                    cached,
                )
                self.assertEqual(output.read_bytes(), b"new")
                self.assertEqual(
                    restore_toolchain_archive(record, root / "cache", verify_cache=True),
                    cached,
                )
            download.assert_called_once_with(record["url"], timeout=120)

    def test_ndk_uses_android_home_sdk_root(self) -> None:
        lock = load_lock()
        revision = "30.0.16248370"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ndk = root / "sdk/ndk" / revision
            ndk.mkdir(parents=True)
            (ndk / "source.properties").write_text(
                f"Pkg.Revision = {revision}\n", encoding="utf-8"
            )
            with mock.patch.dict(
                os.environ,
                {"ANDROID_HOME": str(root / "sdk")},
                clear=True,
            ):
                self.assertEqual(
                    resolve_android_ndk(lock, None, root / "cache"), ndk.resolve()
                )

    def test_resolve_upstream_sources_overrides_tracking_deps_in_memory(self) -> None:
        lock = load_lock()
        master_commit = "a" * 40
        pinned_commit = "c" * 40

        def fake_snapshot(lock_raw, _cache, *, mpv_commit=None):
            res = json.loads(json.dumps(lock_raw))
            chosen = mpv_commit or master_commit
            res["commit"] = chosen
            res["dependencies"]["mpv"]["commit"] = chosen
            res["dependencies"]["mpv"]["version"] = f"git-{chosen[:12]}"
            return res

        with (
            mock.patch(
                "libmpv_build.builder.resolve_upstream_snapshot",
                side_effect=fake_snapshot,
            ) as snapshot_mock,
            mock.patch(
                "libmpv_build.builder.short_commit_hash",
                side_effect=lambda _n, _r, _c, sha: sha[:7],
            ),
        ):
            overridden = resolve_upstream_sources(lock, Path("unused-cache"))
            explicit = resolve_upstream_sources(
                lock, Path("unused-cache"), mpv_commit=pinned_commit
            )
        self.assertIsNone(snapshot_mock.call_args_list[0].kwargs["mpv_commit"])
        self.assertEqual(snapshot_mock.call_args_list[1].kwargs["mpv_commit"], pinned_commit)
        self.assertEqual(overridden.commit, master_commit)
        self.assertEqual(overridden.artifact_id, "aaaaaaa-r1")
        self.assertEqual(explicit.commit, pinned_commit)
        self.assertEqual(explicit.artifact_id, "ccccccc-r1")
        self.assertEqual(lock.commit, load_lock().commit)

    def test_container_build_forwards_mpv_commit(self) -> None:
        lock = load_lock()
        pinned = "c" * 40
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "Dockerfile").write_text("FROM ubuntu:26.04\n")
            (root / "dependencies.json").write_text(json.dumps(lock.raw))
            with (
                mock.patch("libmpv_build.builder.require_executable"),
                mock.patch(
                    "libmpv_build.builder.build_container_image",
                    return_value="libmpv-build:test",
                ),
                mock.patch("libmpv_build.builder.run_cmd") as run,
            ):
                run_in_container(
                    lock,
                    ["linux-x64"],
                    build_all=False,
                    ndk=None,
                    toolchain=None,
                    verify_cache=False,
                    mpv_commit=pinned,
                    root=root,
                )
            cmd = run.call_args.args[0]
            self.assertIn("--mpv-commit", cmd)
            self.assertEqual(cmd[cmd.index("--mpv-commit") + 1], pinned)

    def test_build_targets_resolves_upstream_and_cleans_stale_dist(
        self,
    ) -> None:
        lock = load_lock()
        master_commit = "d" * 40
        overridden = replace(
            lock,
            commit=master_commit,
            short_commit="ddddddd",
            dependencies={
                **lock.dependencies,
                "mpv": replace(
                    lock.dependencies["mpv"],
                    branch="master",
                    version="git-ddddddd",
                    commit=master_commit,
                ),
            },
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "targets.json").write_text(
                (Path(__file__).parents[1] / "targets.json").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            dist = root / "dist"
            dist.mkdir()
            old_master_zip = dist / "libmpv-1111111-r1-linux-x64.zip"
            other_target_zip = dist / "libmpv-ddddddd-r1-windows-x64.zip"
            old_master_zip.write_bytes(b"old-master")
            other_target_zip.write_bytes(b"other-target")
            with (
                mock.patch.dict(os.environ, {"LIBMPV_BUILD_CONTAINER": "1"}),
                mock.patch(
                    "libmpv_build.builder.resolve_upstream_sources",
                    return_value=overridden,
                ) as resolver,
                mock.patch.object(
                    TargetBuilder, "build", return_value={"artifactId": "ddddddd-r1"}
                ) as build_mock,
            ):
                receipts = build_targets(
                    lock,
                    ["linux-x64"],
                    mpv_commit=master_commit,
                    root=root,
                )
            resolver.assert_called_once_with(
                lock, root / ".cache", mpv_commit=master_commit
            )
            build_mock.assert_called_once()
            self.assertEqual(receipts, [{"artifactId": "ddddddd-r1"}])
            self.assertTrue(other_target_zip.is_file())
            self.assertFalse(old_master_zip.exists())


if __name__ == "__main__":
    unittest.main()
