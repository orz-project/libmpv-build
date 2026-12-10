from __future__ import annotations

import ctypes
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from libmpv_build.config import STATIC_PACKAGES
from libmpv_build.patching import (
    PatchError,
    enforce_static_meson_dependencies,
    patch_ffmpeg_mlp_labels,
    patch_freetype_modules,
    patch_mpv_meson,
    replace_exact,
    rewrite_linux_pc_system_libs,
)


class PatchingTests(unittest.TestCase):
    def test_ffmpeg_mlp_labels_are_global_for_all_fir_and_iir_definitions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            source = Path(td)
            target = source / "libavcodec/x86/mlpdsp_init.c"
            target.parent.mkdir(parents=True)
            original = (
                '#include "libavcodec/mlp.h"\n'
                '#define MLPMUL(label) LABEL_MANGLE(label) ":\\n\\t"\n'
                '#define FIRMULREG(label) LABEL_MANGLE(label) ":\\n\\t"\n'
                '#define IIRMUL(label) LABEL_MANGLE(label) ":\\n\\t"\n'
                'LABEL_MANGLE(ff_mlp_firorder_0) ":\\n\\t"\n'
                'LABEL_MANGLE(ff_mlp_iirorder_0) ":\\n\\t"\n'
            )
            target.write_text(original, encoding="utf-8")
            patch_ffmpeg_mlp_labels(source)
            patched = target.read_text(encoding="utf-8")
            self.assertIn('".globl " LABEL_MANGLE(label)', patched)
            self.assertIn(".hidden ", patched)
            for macro in ("MLPMUL", "FIRMULREG", "IIRMUL"):
                self.assertIn(
                    f"#define {macro}(label) MLP_GLOBAL_LABEL(label)", patched
                )
            self.assertIn('MLP_GLOBAL_LABEL(ff_mlp_firorder_0) ":\\n\\t"', patched)
            self.assertIn('MLP_GLOBAL_LABEL(ff_mlp_iirorder_0) ":\\n\\t"', patched)
            with self.assertRaises(PatchError):
                patch_ffmpeg_mlp_labels(source)
            self.assertEqual(target.read_text(encoding="utf-8"), patched)

    def test_ffmpeg_mlp_patch_rejects_changed_anchors_without_partial_writes(self) -> None:
        for includes, labels in ((0, 5), (2, 5), (1, 4), (1, 6)):
            with (
                self.subTest(includes=includes, labels=labels),
                tempfile.TemporaryDirectory() as td,
            ):
                source = Path(td)
                target = source / "libavcodec/x86/mlpdsp_init.c"
                target.parent.mkdir(parents=True)
                original = (
                    '#include "libavcodec/mlp.h"\n' * includes
                    + 'LABEL_MANGLE(label) ":\\n\\t"\n' * labels
                )
                target.write_text(original, encoding="utf-8")
                with self.assertRaises(PatchError):
                    patch_ffmpeg_mlp_labels(source)
                self.assertEqual(target.read_text(encoding="utf-8"), original)

    @unittest.skipUnless(
        sys.platform.startswith("linux")
        and shutil.which("clang")
        and shutil.which("ld.lld")
        and shutil.which("nm"),
        "requires Linux clang, lld, and nm",
    )
    def test_ffmpeg_mlp_labels_link_across_full_lto_partitions_without_exports(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            source = Path(td)
            compiler_flags = [
                "-O2", "-fPIC", "-flto=full", "-fuse-ld=lld",
                "-shared", "-Wl,--lto-partitions=2", "-Wl,--no-undefined",
            ]
            probe_source = source / "probe.c"
            probe_library = source / "probe.so"
            probe_source.write_text("void probe(void) {}\n", encoding="utf-8")
            probe = subprocess.run(
                ["clang", *compiler_flags, str(probe_source), "-o", str(probe_library)],
                check=False,
                capture_output=True,
                text=True,
            )
            if probe.returncode:
                self.skipTest("host clang/lld lacks Full LTO partition support")
            try:
                ctypes.CDLL(str(probe_library))
            except OSError as error:
                self.skipTest(f"host cannot load test shared libraries: {error}")
            target = source / "libavcodec/x86/mlpdsp_init.c"
            target.parent.mkdir(parents=True)
            (source / "libavcodec/mlp.h").write_text(
                '#define LABEL_MANGLE(label) #label\n', encoding="utf-8"
            )
            symbols = [f"ff_mlp_firorder_{order}" for order in range(9)] + [
                f"ff_mlp_iirorder_{order}" for order in range(5)
            ]
            target.write_text(
                '#include "libavcodec/mlp.h"\n'
                '#define MLPMUL(label) LABEL_MANGLE(label) ":\\n\\t" "nop\\n\\t"\n'
                '#define FIRMULREG(label) LABEL_MANGLE(label) ":\\n\\t" "nop\\n\\t"\n'
                '#define IIRMUL(label) LABEL_MANGLE(label) ":\\n\\t" "nop\\n\\t"\n'
                + "".join(f"extern char {symbol};\n" for symbol in symbols)
                + "static const void *const table[] = {"
                + ",".join(f"&{symbol}" for symbol in symbols)
                + "};\n"
                + "void *get_label(unsigned index) { return (void *)table[index % 14]; }\n"
                + "void define_labels(void) { __asm__ volatile(\n"
                + "".join(f"MLPMUL({symbol})\n" for symbol in symbols if not symbol.endswith("_0"))
                + 'LABEL_MANGLE(ff_mlp_firorder_0) ":\\n\\tnop\\n\\t"\n'
                + 'LABEL_MANGLE(ff_mlp_iirorder_0) ":\\n\\tnop\\n\\t"\n'
                + "); }\n",
                encoding="utf-8",
            )
            patch_ffmpeg_mlp_labels(source)
            library = source / "mlp.so"
            subprocess.run(
                [
                    "clang", *compiler_flags,
                    "-I", str(source), str(target), "-o", str(library),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            exports = subprocess.check_output(
                ["nm", "-D", "--defined-only", str(library)], text=True
            )
            self.assertNotIn("ff_mlp_", exports)
            loaded = ctypes.CDLL(str(library))
            loaded.get_label.argtypes = [ctypes.c_uint]
            loaded.get_label.restype = ctypes.c_void_p
            self.assertTrue(all(loaded.get_label(index) for index in range(14)))

    def test_replace_exact_fails_fast_on_missing_or_multiple(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "file.txt"
            target.write_text("alpha beta alpha", encoding="utf-8")
            with self.assertRaises(PatchError):
                replace_exact(target, "missing", "x", expected_count=1)
            with self.assertRaises(PatchError):
                replace_exact(target, "alpha", "x", expected_count=1)
            replace_exact(target, "beta", "gamma", expected_count=1)
            self.assertEqual(target.read_text(encoding="utf-8"), "alpha gamma alpha")

    def test_static_meson_dependencies_and_mpv_patch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = Path(td)
            meson = src / "meson.build"
            meson.write_text(
                "d1 = dependency('libavcodec', required: true)\n"
                "d2 = dependency('zlib', static: true)\n"
                "d3 = dependency('egl')\n"
                "libmpv = library('mpv', sources,\n"
                "  link_args: cc.get_supported_link_arguments(['-Wl,-Bsymbolic']),\n"
                ")\n",
                encoding="utf-8",
            )
            changed = enforce_static_meson_dependencies(src, STATIC_PACKAGES)
            self.assertEqual(changed, 1)
            text = meson.read_text(encoding="utf-8")
            self.assertIn(
                "dependency('libavcodec', static: true, required: true)", text
            )
            self.assertEqual(text.count("static: true"), 2)
            self.assertIn("dependency('egl')", text)

            patch_mpv_meson(
                src, final_link_args=["-Wl,--as-needed"], enable_cpp_link=True
            )
            patched = meson.read_text(encoding="utf-8")
            self.assertIn("add_languages('cpp', native: false)", patched)
            self.assertIn("link_language: 'cpp'", patched)
            self.assertIn("['-Wl,--as-needed']", patched)

    def test_static_meson_patch_ignores_comments_strings_and_nested_keyword_arguments(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            source = Path(td)
            meson = source / "meson.build"
            meson.write_text(
                "# dependency('libass', static: false)\n"
                "message(\"dependency('libass', static: false)\")\n"
                "dep = dependency ('libass',\n"
                "  # static: false is not a keyword argument\n"
                "  required: some_function(static: false),\n"
                ")\n",
                encoding="utf-8",
            )
            self.assertEqual(
                enforce_static_meson_dependencies(source, STATIC_PACKAGES), 1
            )
            patched = meson.read_text(encoding="utf-8")
            self.assertEqual(patched.count("static: true"), 1)
            self.assertIn("dependency ('libass', static: true,", patched)
            self.assertIn("# dependency('libass', static: false)", patched)
            self.assertIn("message(\"dependency('libass', static: false)\")", patched)

    def test_mpv_static_iconv_probes_the_installed_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            source = Path(td)
            meson = source / "meson.build"
            original = "iconv = dependency('iconv', required: get_option('iconv'))\n"
            meson.write_text(original, encoding="utf-8")
            enforce_static_meson_dependencies(source, STATIC_PACKAGES)
            patch_mpv_meson(
                source,
                final_link_args=[],
                enable_cpp_link=False,
                static_iconv_dir=Path("/prefix/lib"),
            )
            self.assertEqual(
                meson.read_text(encoding="utf-8"),
                "iconv = cc.find_library('iconv', dirs: ['/prefix/lib'], "
                "static: true, required: get_option('iconv'))\n",
            )
            with self.assertRaises(PatchError):
                patch_mpv_meson(
                    source,
                    final_link_args=[],
                    enable_cpp_link=False,
                    static_iconv_dir=Path("/prefix/lib"),
                )

    def test_static_meson_patch_rejects_conflicting_or_unterminated_dependency(
        self,
    ) -> None:
        cases = (
            "dep = dependency('libass', static: false)\n",
            "dep = dependency('libass', static: get_option('prefer_static'))\n",
            "dep = dependency('libass', required: true\n",
        )
        for original in cases:
            with self.subTest(original=original), tempfile.TemporaryDirectory() as td:
                source = Path(td)
                meson = source / "meson.build"
                meson.write_text(original, encoding="utf-8")
                with self.assertRaises(PatchError):
                    enforce_static_meson_dependencies(source, STATIC_PACKAGES)
                self.assertEqual(meson.read_text(encoding="utf-8"), original)

    def test_rewrite_linux_pc_system_libs_leaves_unmatched_untouched(self) -> None:
        shared = Path("/usr/lib/x86_64-linux-gnu/libfixture.so")
        versioned = Path("/usr/lib/x86_64-linux-gnu/libfixture.so.1")
        for available in (shared, versioned, None):
            with self.subTest(available=available), tempfile.TemporaryDirectory() as td:
                pc_dir = Path(td)
                pc = pc_dir / "sample.pc"
                original = "Libs: -L/tmp/lib -lcustom -lfixture\n"
                pc.write_text(original, encoding="utf-8")
                with mock.patch.object(
                    Path, "is_file", autospec=True,
                    side_effect=lambda path, expected=available: path == expected,
                ):
                    if available is None:
                        with self.assertRaises(RuntimeError):
                            rewrite_linux_pc_system_libs(
                                pc_dir, frozenset({"libfixture.so.1"})
                            )
                        self.assertEqual(pc.read_text(encoding="utf-8"), original)
                    else:
                        rewrite_linux_pc_system_libs(
                            pc_dir, frozenset({"libfixture.so.1"})
                        )
                        self.assertEqual(
                            pc.read_text(encoding="utf-8"),
                            f"Libs: -L/tmp/lib -lcustom {available}\n",
                        )

    def test_patch_freetype_modules_disables_legacy_and_fails_fast(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = Path(td)
            cfg = src / "modules.cfg"
            lines = [
                "FONT_MODULES += truetype",
                "FONT_MODULES += type1",
                "BASE_EXTENSIONS += fttype1.c",
                "BASE_EXTENSIONS += ftwinfnt.c",
            ]
            disabled = ("FONT_MODULES += type1", "BASE_EXTENSIONS += ftwinfnt.c")
            cfg.write_text("\n".join(lines) + "\n", encoding="utf-8")
            patch_freetype_modules(src, disabled_modules=disabled)
            patched = cfg.read_text(encoding="utf-8")
            self.assertIn("FONT_MODULES += truetype\n", patched)
            self.assertIn("# FONT_MODULES += type1\n", patched)
            self.assertIn("\nBASE_EXTENSIONS += fttype1.c\n", patched)
            self.assertNotIn("# BASE_EXTENSIONS += fttype1.c", patched)
            self.assertIn("# BASE_EXTENSIONS += ftwinfnt.c\n", patched)
            with self.assertRaises(PatchError):
                patch_freetype_modules(src, disabled_modules=disabled)

if __name__ == "__main__":
    unittest.main()
