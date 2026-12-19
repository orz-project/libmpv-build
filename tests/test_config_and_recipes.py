from __future__ import annotations

import copy
import inspect
import json
import shutil
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from libmpv_build import ROOT
from libmpv_build.config import OPTIMIZATION_TIERS, TARGETS, load_lock, load_profiles
from libmpv_build.recipes import (
    ANDROID_DECODER_SURFACE_PATCH,
    RECIPES,
    BuildContext,
    _build_shaderc,
    _build_wayland,
    _ffmpeg_flags,
    _validate_ffmpeg_components,
    dependency_identity,
    resolve_build_order,
)
from libmpv_build.runners import run_meson
from libmpv_build.toolchains import ToolchainContext


class ConfigAndRecipesTests(unittest.TestCase):
    def test_shaderc_uses_cmake_generated_pkgconfig_with_relocatable_prefix(
        self,
    ) -> None:
        lock = load_lock(ROOT / "dependencies.json")
        profile = load_profiles(ROOT / "targets.json")["windows-x64"]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / "src/shaderc"
            (source / "libshaderc/include/shaderc").mkdir(parents=True)
            (source / "libshaderc/include/shaderc/shaderc.h").write_text(
                "// shaderc\n", encoding="utf-8"
            )
            for child in ("glslang", "spirv-tools", "spirv-headers"):
                (root / f"src/{child}").mkdir(parents=True)
            build_dir = root / "build/shaderc"
            (build_dir / "libshaderc").mkdir(parents=True)
            (build_dir / "libshaderc/libshaderc_combined.a").write_bytes(b"archive")
            (build_dir / "shaderc_combined.pc").write_text(
                "prefix=/abs/prefix\n"
                "libdir=${prefix}/lib\n"
                "includedir=${prefix}/include\n\n"
                "Name: shaderc\n"
                "Version: 2026.5.0\n"
                "Libs: -L${libdir} -lshaderc_combined\n",
                encoding="utf-8",
            )
            stage_prefix = root / "stage"
            tc = ToolchainContext(
                jobs=1,
                profile=profile,
                toolroot=None,
                prefix=root / "prefix",
                cc="clang",
                cxx="clang++",
                ar="llvm-ar",
                ranlib="llvm-ranlib",
                nm="llvm-nm",
                strip="llvm-strip",
                objcopy="llvm-objcopy",
                windres="windres",
                compiler_version="clang",
                cflags=[],
                cxxflags=[],
                ldflags=[],
                env={},
            )
            ctx = BuildContext(
                lock=lock,
                tc=tc,
                base_dir=root,
                jobs=1,
                prepare_source=lambda name: root / f"src/{name}",
                build_dir_for=lambda _name: build_dir,
            )
            with mock.patch(
                "libmpv_build.recipes.run_cmake", return_value=build_dir
            ) as cmake_mock:
                _build_shaderc(ctx, root / "destdir", stage_prefix)

                self.assertEqual(
                    cmake_mock.call_args.kwargs["targets"],
                    ["shaderc_combined", "shaderc_combined-pkg-config"],
                )
                pc_text = (stage_prefix / "lib/pkgconfig/shaderc.pc").read_text(
                    encoding="utf-8"
                )
                self.assertIn("prefix=${pcfiledir}/../..", pc_text)
                self.assertIn("Version: 2026.5.0", pc_text)
                self.assertNotIn("/abs/prefix", pc_text)

                (build_dir / "shaderc_combined.pc").write_text(
                    "prefix=/abs/prefix\nVersion: git-c3e1f22aed55\n", encoding="utf-8"
                )
                with self.assertRaisesRegex(
                    RuntimeError, "Unexpected shaderc pkg-config"
                ):
                    _build_shaderc(ctx, root / "destdir", root / "stage-bad")

    def test_uchardet_and_dav1d_scope_x64_options_and_disable_unused_cpp_and_cli(
        self,
    ) -> None:
        profiles = load_profiles()
        lock = load_lock()
        for target in ("windows-x64", "android-x86_64", "linux-x64"):
            uchardet_sig = RECIPES["uchardet"].signature_for(profiles[target], lock)
            self.assertIn("-DCHECK_SSE2=ON", uchardet_sig["options"])
            for flag in ("-fno-exceptions", "-fno-rtti"):
                self.assertIn(flag, uchardet_sig["extraCxxflags"])
            dav1d_sig = RECIPES["dav1d"].signature_for(profiles[target], lock)
            self.assertIn("stack_alignment=16", dav1d_sig["options"])

        arm_uchardet = RECIPES["uchardet"].signature_for(
            profiles["android-arm64-v8a"], lock
        )
        self.assertNotIn("-DCHECK_SSE2=ON", arm_uchardet["options"])
        for flag in ("-fno-exceptions", "-fno-rtti"):
            self.assertIn(flag, arm_uchardet["extraCxxflags"])
        arm_dav1d = RECIPES["dav1d"].signature_for(profiles["android-arm64-v8a"], lock)
        self.assertNotIn("stack_alignment=16", arm_dav1d["options"])

        fribidi_sig = RECIPES["fribidi"].signature_for(profiles["linux-x64"], lock)
        self.assertIn("bin=false", fribidi_sig["options"])
        placebo_sig = RECIPES["libplacebo"].signature_for(profiles["linux-x64"], lock)
        self.assertIn("cpp_eh=none", placebo_sig["options"])
        self.assertIn("cpp_rtti=false", placebo_sig["options"])
        self.assertEqual(OPTIMIZATION_TIERS["spirv-cross"], "Oz")
        shaderc_sig = RECIPES["shaderc"].signature_for(profiles["windows-x64"], lock)
        self.assertIn("-DDISABLE_EXCEPTIONS=ON", shaderc_sig["options"])
        self.assertIn("-DDISABLE_RTTI=ON", shaderc_sig["options"])
        self.assertEqual(shaderc_sig["opt"], "Oz")
        wayland_sig = RECIPES["wayland"].signature_for(profiles["linux-x64"], lock)
        self.assertIs(wayland_sig["lto"], False)

    def test_topological_order_per_target(self) -> None:
        lock = load_lock(ROOT / "dependencies.json")
        profiles = load_profiles(ROOT / "targets.json")
        for target in TARGETS:
            order = resolve_build_order(target, lock, profiles[target])
            self.assertEqual(order[-1], "mpv")
            self.assertIn("zlib-ng", order)
            self.assertIn("libxml2", order)
            self.assertIn("uchardet", order)
            self.assertIn("vulkan-headers", order)
            self.assertLess(order.index("vulkan-headers"), order.index("libplacebo"))
            if target == "windows-x64":
                self.assertIn("--enable-directwrite", profiles[target].libass)
                self.assertIn("--disable-fontconfig", profiles[target].libass)
                self.assertNotIn("fontconfig", order)
                self.assertIn("win-iconv", order)
                self.assertLess(order.index("win-iconv"), order.index("ffmpeg"))
                self.assertNotIn("libiconv", order)
                self.assertIn("nv-codec-headers", order)
                self.assertIn("shaderc", order)
                self.assertIn("spirv-cross", order)
            elif target == "linux-x64":
                self.assertIn("fontconfig", order)
                self.assertIn("nv-codec-headers", order)
                self.assertIn("wayland", order)
                self.assertIn("wayland-protocols", order)
                self.assertIn("wayland=enabled", profiles[target].mpv)
                self.assertIn("dmabuf-wayland=enabled", profiles[target].mpv)
                self.assertNotIn("win-iconv", order)
                self.assertNotIn("libiconv", order)
                self.assertNotIn("shaderc", order)
            else:
                self.assertIn("fontconfig", order)
                self.assertIn("libiconv", order)
                self.assertLess(order.index("libiconv"), order.index("ffmpeg"))
                self.assertNotIn("win-iconv", order)
                self.assertNotIn("nv-codec-headers", order)
                self.assertNotIn("wayland", order)
                self.assertNotIn("wayland-protocols", order)
                self.assertNotIn("shaderc", order)

    def test_dependency_identity_isolation(self) -> None:
        lock = load_lock(ROOT / "dependencies.json")
        profiles = load_profiles(ROOT / "targets.json")
        profile = profiles["linux-x64"]
        order = resolve_build_order("linux-x64", lock, profile)

        def compute_all(cur_lock, jobs=1) -> dict[str, str]:
            ids: dict[str, str] = {}
            for name in order:
                ids[name] = dependency_identity(
                    name,
                    lock=cur_lock,
                    profile=profile,
                    jobs=jobs,
                    compiler_version="clang-14.0",
                    upstream_ids=ids,
                )
            return ids

        base_ids = compute_all(lock)
        parallel_ids = compute_all(lock, jobs=16)
        self.assertEqual(
            {name for name in order if parallel_ids[name] != base_ids[name]},
            {"mpv"},
        )

        # Mutate mpv commit: only mpv should invalidate
        raw_mpv = copy.deepcopy(lock.raw)
        raw_mpv["dependencies"]["mpv"]["commit"] = (
            "b" * 40 if lock.dependencies["mpv"].commit == "a" * 40 else "a" * 40
        )

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "dependencies.json"
            p.write_text(json.dumps(raw_mpv), encoding="utf-8")
            mpv_ids = compute_all(load_lock(p))
        for name in order:
            if name == "mpv":
                self.assertNotEqual(mpv_ids[name], base_ids[name])
            else:
                self.assertEqual(mpv_ids[name], base_ids[name])

        # Mutate zlib-ng commit: zlib-ng and its dependents invalidate, while independent deps stay cached
        raw_zlib = copy.deepcopy(lock.raw)
        raw_zlib["dependencies"]["zlib-ng"]["commit"] = (
            "a" * 40 if lock.dependencies["zlib-ng"].commit == "b" * 40 else "b" * 40
        )
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "dependencies.json"
            p.write_text(json.dumps(raw_zlib), encoding="utf-8")
            zlib_ids = compute_all(load_lock(p))
        for independent in ("dav1d", "fribidi", "libunibreak", "uchardet"):
            self.assertEqual(zlib_ids[independent], base_ids[independent])
        for dependent in ("zlib-ng", "freetype", "ffmpeg", "mpv"):
            self.assertNotEqual(zlib_ids[dependent], base_ids[dependent])

    def test_identity_tracks_target_abi_and_actual_recipe_implementation(self) -> None:
        lock = load_lock()
        profile = load_profiles()["android-arm64-v8a"]

        def identity(cur_profile, name="zlib-ng", upstream=None):
            return dependency_identity(
                name,
                lock=lock,
                profile=cur_profile,
                jobs=1,
                compiler_version="clang",
                upstream_ids=upstream or {},
            )

        original = identity(profile)
        for changes in (
            {"api": 29},
            {"cpu": "x86_64"},
            {"triple": "x86_64-linux-android"},
        ):
            with self.subTest(changes=changes):
                self.assertNotEqual(original, identity(replace(profile, **changes)))

        original_source = inspect.getsource

        def changed_source(function):
            return original_source(function) + (
                "\nchanged build flags" if function is RECIPES["mpv"].build else ""
            )

        upstream = {name: "stable" for name in RECIPES["mpv"].deps_for(profile.system)}
        mpv_identity = identity(profile, "mpv", upstream)
        with mock.patch(
            "libmpv_build.recipes.inspect.getsource", side_effect=changed_source
        ):
            self.assertEqual(original, identity(profile))
            self.assertNotEqual(mpv_identity, identity(profile, "mpv", upstream))

    def test_identity_tracks_shared_runner_changes(self) -> None:
        lock = load_lock()
        profile = load_profiles()["linux-x64"]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            shutil.copytree(ROOT / "libmpv_build", root / "libmpv_build")
            shutil.copy2(ROOT / "build-config.json", root / "build-config.json")
            shutil.copy2(ROOT / "Dockerfile", root / "Dockerfile")

            def identity():
                return dependency_identity(
                    "zlib-ng",
                    lock=lock,
                    profile=profile,
                    jobs=1,
                    compiler_version="clang",
                    upstream_ids={},
                    root=root,
                )

            original = identity()
            for filename in ("runners.py", "process.py", "parallelism.py"):
                with self.subTest(filename=filename):
                    helper = root / "libmpv_build" / filename
                    contents = helper.read_text(encoding="utf-8")
                    helper.write_text(contents + "\n# Updated build policy\n", encoding="utf-8")
                    self.assertNotEqual(original, identity())
                    helper.write_text(contents, encoding="utf-8")
            cfg = root / "build-config.json"
            cfg_data = json.loads(cfg.read_text(encoding="utf-8"))
            current_opt = cfg_data["optimizationTiers"]["zlib-ng"]
            cfg_data["optimizationTiers"]["zlib-ng"] = (
                "O3" if current_opt == "O2" else "O2"
            )
            cfg.write_text(json.dumps(cfg_data), encoding="utf-8")
            self.assertNotEqual(original, identity())

    def test_decoder_surface_patch_only_invalidates_android_mpv(self) -> None:
        lock = load_lock()
        profiles = load_profiles()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            shutil.copytree(ROOT / "libmpv_build", root / "libmpv_build")
            shutil.copytree(ROOT / "patches", root / "patches")
            shutil.copy2(ROOT / "build-config.json", root / "build-config.json")
            shutil.copy2(ROOT / "Dockerfile", root / "Dockerfile")

            def identities() -> dict[tuple[str, str], str]:
                return {
                    (target, name): dependency_identity(
                        name,
                        lock=lock,
                        profile=profile,
                        jobs=1,
                        compiler_version="clang",
                        upstream_ids={
                            dep: "stable" for dep in RECIPES[name].deps_for(profile.system)
                        },
                        root=root,
                    )
                    for target, profile in profiles.items()
                    for name in ("mpv", "zlib-ng")
                }

            before = identities()
            with (root / ANDROID_DECODER_SURFACE_PATCH).open("ab") as patch:
                patch.write(b"\n")
            after = identities()
            self.assertEqual(
                {item for item in before if before[item] != after[item]},
                {("android-arm64-v8a", "mpv"), ("android-x86_64", "mpv")},
            )

    def test_ffmpeg_disables_debug_and_deduplicates_flags(self) -> None:
        profiles = load_profiles()
        expected_opt = OPTIMIZATION_TIERS["ffmpeg"]
        for target, expect_hidden in (
            ("linux-x64", True),
            ("windows-x64", True),
            ("android-arm64-v8a", False),
            ("android-x86_64", False),
        ):
            with self.subTest(target=target):
                profile = profiles[target]
                tc = ToolchainContext(
                    jobs=1,
                    profile=profile,
                    toolroot=None,
                    prefix=Path("/prefix"),
                    cc="clang",
                    cxx="clang++",
                    ar="ar",
                    ranlib="ranlib",
                    nm="nm",
                    strip="strip",
                    objcopy="objcopy",
                    windres=None,
                    compiler_version="clang",
                    cflags=[
                        "-Oz",
                        "-flto=full",
                        "-I/prefix/include",
                        "-fvisibility=hidden",
                    ],
                    cxxflags=[
                        "-Oz",
                        "-flto=full",
                        "-I/prefix/include",
                        "-fvisibility=hidden",
                    ],
                    ldflags=["-fuse-ld=lld", "-flto=full", "-Wl,--lto-O2"],
                    env={"CFLAGS": "-Oz -fvisibility=hidden", "LDFLAGS": ""},
                )
                flags, env = _ffmpeg_flags(tc)
                self.assertIn("--disable-debug", flags)
                self.assertEqual(
                    [flag for flag in flags if flag.startswith("--enable-encoder=")],
                    ["--enable-encoder=png"],
                )
                self.assertLess(
                    flags.index("--disable-encoders"),
                    flags.index("--enable-encoder=png"),
                )
                self.assertIn(f"--optflags=-{expected_opt}", flags)
                self.assertIn("--enable-lto=full", flags)
                self.assertIn("--enable-libxml2", flags)
                self.assertIn("--enable-iconv", flags)
                if target.startswith("android"):
                    self.assertIn("--extra-libs=-liconv", flags)
                self.assertIn("--disable-decoders", flags)
                self.assertIn("--disable-demuxers", flags)
                self.assertIn("--disable-parsers", flags)
                self.assertIn("--disable-bsfs", flags)
                self.assertTrue(any(f.startswith("--enable-decoder=") for f in flags))
                self.assertTrue(any(f.startswith("--enable-demuxer=") for f in flags))
                self.assertTrue(any(f.startswith("--enable-parser=") for f in flags))
                self.assertTrue(any(f.startswith("--enable-bsf=") for f in flags))
                self.assertNotIn("--enable-small", flags)
                extra_cflags_arg = next(
                    f for f in flags if f.startswith("--extra-cflags=")
                )
                extra_cflags_tokens = extra_cflags_arg.removeprefix(
                    "--extra-cflags="
                ).split()
                self.assertFalse(any(t.startswith("-O") for t in extra_cflags_tokens))
                self.assertFalse(any(t.startswith("-flto") for t in extra_cflags_tokens))
                self.assertEqual(extra_cflags_tokens.count("-I/prefix/include"), 1)
                extra_ldflags_arg = next(
                    f for f in flags if f.startswith("--extra-ldflags=")
                )
                extra_ldflags_tokens = extra_ldflags_arg.removeprefix(
                    "--extra-ldflags="
                ).split()
                self.assertFalse(
                    any(t.startswith("-flto") for t in extra_ldflags_tokens)
                )
                self.assertIn("-L/prefix/lib", extra_ldflags_tokens)
                self.assertIn(f"-{expected_opt}", env["CFLAGS"])
                if expected_opt != "Oz":
                    self.assertNotIn("-Oz", env["CFLAGS"])
                if expect_hidden:
                    self.assertIn("-fvisibility=hidden", env["CFLAGS"])
                else:
                    self.assertNotIn("-fvisibility=hidden", env["CFLAGS"])

    def test_wayland_native_setup_uses_the_target_toolchain_without_cross_build(
        self,
    ) -> None:
        tc = mock.Mock()
        tc.cflags_for.return_value = ["-Oz", "-flto=full"]
        tc.cxxflags_for.return_value = ["-Oz", "-flto=full"]
        tc.env = {}
        tc.prefix = Path("/prefix")
        with (
            mock.patch("libmpv_build.runners.require_executable", return_value="meson"),
            mock.patch("libmpv_build.runners.run_cmd") as run,
        ):
            run_meson(
                tc,
                Path("/base"),
                Path("/source"),
                Path("/build"),
                Path("/dest"),
                2,
                native=True,
            )
        setup = run.call_args_list[0].args[0]
        self.assertNotIn("--cross-file", setup)
        self.assertEqual(setup.count("--native-file"), 1)
        self.assertIn(Path("/base/cross.ini"), setup)
        self.assertNotIn(Path("/base/native.ini"), setup)
        self.assertIn("-Dc_args=['-Oz', '-flto=full']", setup)

    def test_wayland_recipe_skips_lto(self) -> None:
        lock = load_lock()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            stage_prefix = root / "stage"
            tc = mock.Mock()
            ctx = BuildContext(
                lock=lock,
                tc=tc,
                base_dir=root,
                jobs=4,
                prepare_source=lambda name: root / f"src/{name}",
                build_dir_for=lambda name: root / f"build/{name}",
            )
            with (
                mock.patch("libmpv_build.recipes.run_meson") as meson_mock,
                mock.patch("libmpv_build.recipes.extract_staged_prefix"),
            ):
                _build_wayland(ctx, root / "dest", stage_prefix)
            self.assertIs(meson_mock.call_args.kwargs["native"], True)
            self.assertIs(meson_mock.call_args.kwargs["shared"], True)
            self.assertIs(meson_mock.call_args.kwargs["lto"], False)

    def test_ffmpeg_rejects_silent_component_disabling_and_unknown_names(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            build_dir = Path(td)
            with (
                mock.patch(
                    "libmpv_build.recipes._ffmpeg_decoders", return_value=("h264",)
                ),
                mock.patch("libmpv_build.recipes.FFMPEG_DEMUXERS", ("image_png_pipe",)),
                mock.patch("libmpv_build.recipes.FFMPEG_PARSERS", ()),
                mock.patch("libmpv_build.recipes.FFMPEG_BSFS", ()),
                mock.patch("libmpv_build.recipes.FFMPEG_PROTOCOLS", ()),
                mock.patch(
                    "libmpv_build.recipes.FFMPEG_FILTERS",
                    ("buffer", "buffersink", "null"),
                ),
            ):
                header = (
                    "#define CONFIG_H264_DECODER 1\n"
                    "#define CONFIG_PNG_ENCODER 1\n"
                    "#define CONFIG_NULL_FILTER 1\n"
                )
                path = build_dir / "config_components.h"
                for image_macro in ("", "#define CONFIG_IMAGE_PNG_PIPE_DEMUXER 0\n"):
                    with self.subTest(image_macro=image_macro):
                        path.write_text(header + image_macro, encoding="utf-8")
                        with self.assertRaisesRegex(
                            RuntimeError, "image_png_pipe_demuxer"
                        ):
                            _validate_ffmpeg_components(build_dir, "linux")
                path.write_text(
                    header + "#define CONFIG_IMAGE_PNG_PIPE_DEMUXER 1\n",
                    encoding="utf-8",
                )
                _validate_ffmpeg_components(build_dir, "linux")

    def test_ffmpeg_rejects_missing_or_disabled_png_encoder(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            build_dir = Path(td)
            with (
                mock.patch("libmpv_build.recipes._ffmpeg_decoders", return_value=()),
                mock.patch("libmpv_build.recipes.FFMPEG_DEMUXERS", ()),
                mock.patch("libmpv_build.recipes.FFMPEG_PARSERS", ()),
                mock.patch("libmpv_build.recipes.FFMPEG_BSFS", ()),
                mock.patch("libmpv_build.recipes.FFMPEG_PROTOCOLS", ()),
                mock.patch("libmpv_build.recipes.FFMPEG_FILTERS", ()),
            ):
                path = build_dir / "config_components.h"
                for macro in ("", "#define CONFIG_PNG_ENCODER 0\n"):
                    with self.subTest(macro=macro):
                        path.write_text(macro, encoding="utf-8")
                        with self.assertRaisesRegex(RuntimeError, "png_encoder"):
                            _validate_ffmpeg_components(build_dir, "linux")
                path.write_text("#define CONFIG_PNG_ENCODER 1\n", encoding="utf-8")
                _validate_ffmpeg_components(build_dir, "linux")

    def test_ffmpeg_png_encoder_is_part_of_each_target_recipe_identity(self) -> None:
        lock = load_lock()
        for target, profile in load_profiles().items():
            with self.subTest(target=target):
                signature = RECIPES["ffmpeg"].signature_for(profile, lock)
                self.assertEqual(signature["encoders"], ["png"])


if __name__ == "__main__":
    unittest.main()
