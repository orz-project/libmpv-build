from __future__ import annotations

import ast
import configparser
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from libmpv_build.config import TARGETS, load_lock, load_profiles
from libmpv_build.recipes import (
    BuildContext,
    _build_ffmpeg,
    _build_nv_codec_headers,
)
from libmpv_build.runners import (
    run_autotools,
    run_cmake,
    run_meson,
    write_toolchain_files,
)
from libmpv_build.toolchains import ToolchainContext


def toolchain(target: str, root: Path) -> ToolchainContext:
    return ToolchainContext(
        jobs=1,
        profile=load_profiles()[target],
        toolroot=root / "toolchain",
        prefix=root / "prefix",
        cc=f"{target}-clang",
        cxx=f"{target}-clang++",
        ar="llvm-ar",
        ranlib="llvm-ranlib",
        nm="llvm-nm",
        strip="llvm-strip",
        objcopy="llvm-objcopy",
        windres=None,
        compiler_version="clang fixture",
        cflags=["-Oz", "-flto=full"],
        cxxflags=["-Oz", "-flto=full"],
        ldflags=["-flto=full"],
        env={
            **os.environ,
            "CC": f"{target}-clang",
            "CXX": f"{target}-clang++",
            "MAKEFLAGS": "-j1 -l0.001 --jobserver-auth=99,100",
            "MFLAGS": "-j1 -l0.001",
            "GNUMAKEFLAGS": "-j1 -l0.001",
            "MAKELEVEL": "7",
            "CMAKE_BUILD_PARALLEL_LEVEL": "1",
            "CMAKE_INSTALL_PARALLEL_LEVEL": "1",
        },
    )


class ParallelRunnersTests(unittest.TestCase):
    def assert_parallel_environment(self, env: dict[str, str], jobs: int) -> None:
        self.assertEqual(env["CMAKE_BUILD_PARALLEL_LEVEL"], str(jobs))
        self.assertEqual(env["CMAKE_INSTALL_PARALLEL_LEVEL"], str(jobs))
        for key in ("MAKEFLAGS", "MFLAGS", "GNUMAKEFLAGS", "MAKELEVEL"):
            self.assertNotIn(key, env)

    def test_native_host_compilers_share_the_target_link_budget(self) -> None:
        for target in TARGETS:
            with self.subTest(target=target), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                tc = replace(toolchain(target, root), jobs=16)
                with mock.patch(
                    "libmpv_build.runners.require_executable", side_effect=lambda name: name
                ):
                    _, native_file, _ = write_toolchain_files(tc, root)
                native = configparser.ConfigParser()
                native.read(native_file, encoding="utf-8")
                for binary, expected in (
                    ("c", "clang"), ("cpp", "clang++"), ("ar", "llvm-ar")
                ):
                    self.assertEqual(ast.literal_eval(native["binaries"][binary]), expected)
                for language in ("c", "cpp"):
                    link_args = ast.literal_eval(
                        native["built-in options"][f"{language}_link_args"]
                    )
                    self.assertIn("-fuse-ld=lld", link_args)
                    self.assertIn("-Wl,--threads=16", link_args)
                    self.assertIn("-Wl,--lto-partitions=16", link_args)

    def test_all_target_backends_share_the_requested_budget_and_preserve_toolchains(
        self,
    ) -> None:
        for target in TARGETS:
            for backend in (run_meson, run_cmake, run_autotools):
                with (
                    self.subTest(target=target, backend=backend.__name__),
                    tempfile.TemporaryDirectory() as td,
                ):
                    root = Path(td)
                    source = root / "source"
                    source.mkdir()
                    (source / "configure").touch()
                    tc = toolchain(target, root)
                    original_env = tc.env.copy()
                    with (
                        mock.patch(
                            "libmpv_build.runners.require_executable",
                            side_effect=lambda name: name,
                        ),
                        mock.patch("libmpv_build.runners.run_cmd") as run,
                    ):
                        if backend is run_autotools:
                            backend(tc, source, root / "build", root / "dest", 16)
                        else:
                            backend(
                                tc,
                                root,
                                source,
                                root / "build",
                                root / "dest",
                                16,
                            )
                    commands = [call.args[0] for call in run.call_args_list]
                    for call in run.call_args_list:
                        env = call.kwargs["env"]
                        self.assert_parallel_environment(env, 16)
                        self.assertEqual(env["CC"], tc.cc)
                        self.assertEqual(env["CXX"], tc.cxx)
                    self.assertEqual(tc.env, original_env)
                    if backend is run_meson:
                        self.assertIn("-j16", commands[1])
                        self.assertIn("--no-rebuild", commands[2])
                    elif backend is run_cmake:
                        parallel = commands[1].index("--parallel")
                        self.assertEqual(commands[1][parallel + 1], "16")
                    else:
                        for command in commands[1:]:
                            self.assertEqual(command[0], "make")
                            self.assertIn("-j16", command)

    def test_run_meson_without_lto_strips_all_lto_compile_and_link_args(self) -> None:
        for target in TARGETS:
            with self.subTest(target=target), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                tc = replace(
                    toolchain(target, root),
                    cflags=["-Oz", "-flto=full", "-fvisibility=hidden"],
                    cxxflags=["-Oz", "-flto=full", "-fvisibility=hidden"],
                    ldflags=[
                        "-fuse-ld=lld",
                        "-flto=full",
                        "-Wl,--lto-O2",
                        "-Wl,--threads=4",
                        "-Wl,--lto-partitions=4",
                        "-Wl,--Xlink=/opt:lldltopartitions=4",
                    ],
                )
                with (
                    mock.patch(
                        "libmpv_build.runners.require_executable",
                        side_effect=lambda name: name,
                    ),
                    mock.patch("libmpv_build.runners.run_cmd") as run,
                ):
                    run_meson(
                        tc,
                        root,
                        root / "source",
                        root / "build",
                        root / "dest",
                        4,
                        lto=False,
                    )
                setup = run.call_args_list[0].args[0]
                for prefix in ("-Dc_args=", "-Dcpp_args=", "-Dc_link_args=", "-Dcpp_link_args="):
                    arg = next(item for item in setup if isinstance(item, str) and item.startswith(prefix))
                    self.assertNotIn("-flto", arg)
                    self.assertNotIn("--lto-", arg)
                    self.assertNotIn("lldlto", arg)
                c_link = next(item for item in setup if isinstance(item, str) and item.startswith("-Dc_link_args="))
                self.assertIn("-Wl,--threads=4", c_link)
                cpp_link = next(item for item in setup if isinstance(item, str) and item.startswith("-Dcpp_link_args="))
                if tc.profile.system in ("android", "windows"):
                    self.assertIn("-static-libstdc++", cpp_link)
                else:
                    self.assertNotIn("-static-libstdc++", cpp_link)

    def test_custom_make_recipes_parallelize_build_and_install(self) -> None:
        for target in TARGETS:
            for build in (_build_ffmpeg, _build_nv_codec_headers):
                if build is _build_nv_codec_headers and target.startswith("android-"):
                    continue
                with (
                    self.subTest(target=target, recipe=build.__name__),
                    tempfile.TemporaryDirectory() as td,
                ):
                    root = Path(td)
                    tc = toolchain(target, root)
                    ctx = BuildContext(
                        lock=load_lock(),
                        tc=tc,
                        base_dir=root,
                        jobs=16,
                        prepare_source=lambda name, root=root: root / "source" / name,
                        build_dir_for=lambda name, root=root: root / "build" / name,
                    )
                    with (
                        mock.patch("libmpv_build.recipes.run_cmd") as run,
                        mock.patch("libmpv_build.recipes.extract_staged_prefix"),
                        mock.patch("libmpv_build.recipes.patch_ffmpeg_mlp_labels") as patch_mlp,
                        mock.patch("libmpv_build.recipes._validate_ffmpeg_components"),
                        mock.patch(
                            "libmpv_build.recipes._ffmpeg_flags",
                            return_value=([], tc.env.copy()),
                        ),
                    ):
                        build(ctx, root / "dest", root / "stage")
                    make_calls = [
                        call for call in run.call_args_list if call.args[0][0] == "make"
                    ]
                    self.assertTrue(make_calls)
                    self.assertIn("install", make_calls[-1].args[0])
                    for call in make_calls:
                        self.assertIn("-j16", call.args[0])
                        self.assert_parallel_environment(call.kwargs["env"], 16)
                    self.assertEqual(tc.env["CMAKE_BUILD_PARALLEL_LEVEL"], "1")
                    if build is _build_ffmpeg and tc.profile.cpu == "x86_64":
                        patch_mlp.assert_called_once_with(root / "source/ffmpeg")
                    else:
                        patch_mlp.assert_not_called()
