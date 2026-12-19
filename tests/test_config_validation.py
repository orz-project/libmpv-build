from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

from libmpv_build import ROOT
from libmpv_build.config import (
    MINIMUM_MPV_EXPORTS,
    load_build_config,
    load_lock,
    load_profiles,
    validate_https_url,
)


class ConfigValidationTests(unittest.TestCase):
    def lock_with_test_pins(self) -> dict:
        raw = copy.deepcopy(load_lock().raw)
        raw["dependencies"] = {
            name: record
            for name, record in raw["dependencies"].items()
            if "pinFrom" not in record
        }
        for name, path in (
            ("fixture_child", "fixture/child"),
            ("fixture_peer", "fixture/peer"),
        ):
            child = copy.deepcopy(raw["dependencies"]["mpv"])
            child.pop("branch", None)
            child.pop("tag", None)
            child["pinFrom"] = {"type": "gitlink", "parent": "mpv", "path": path}
            raw["dependencies"][name] = child
        return raw

    def test_profiles_reject_mismatched_abi_unsafe_library_and_invalid_options(
        self,
    ) -> None:
        original = json.loads((ROOT / "targets.json").read_text(encoding="utf-8"))
        cases = (
            ("android-arm64-v8a", "system", "linux"),
            ("android-arm64-v8a", "cpu", "x86_64"),
            ("android-arm64-v8a", "triple", "../../host-compiler"),
            ("linux-x64", "library", "../../outside.so"),
            ("windows-x64", "library", "libmpv.so.2"),
            ("android-arm64-v8a", "api", True),
            ("android-arm64-v8a", "api", "28"),
            ("android-arm64-v8a", "api", 19),
            ("android-arm64-v8a", "api", 27),
            ("android-arm64-v8a", "api", 29),
            ("linux-x64", "api", 28),
            ("linux-x64", "ffmpeg", "--disable-debug"),
            ("linux-x64", "mpv", ["x11=enabled\nmalformed"]),
        )
        for target, field, value in cases:
            with (
                self.subTest(target=target, field=field, value=value),
                tempfile.TemporaryDirectory() as td,
            ):
                candidate = copy.deepcopy(original)
                candidate[target][field] = value
                path = Path(td) / "targets.json"
                path.write_text(json.dumps(candidate), encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_profiles(path)

    def test_lock_rejects_invalid_required_fields(self) -> None:
        original = load_lock().raw
        cases = (
            ("toolchains", "windows", "url", "https:///missing-host"),
            ("toolchains", "linux", "image", "ubuntu:24.04"),
            ("toolchains", "linux", "glibc", "2.39"),
            ("dependencies", "mpv", "commit", None),
            ("dependencies", "mpv", "date", "not-a-date"),
            ("dependencies", "mpv", "targets", "linux-x64"),
            ("dependencies", "mpv", "targets", ["linux-x64", "linux-x64"]),
        )
        for section, name, field, value in cases:
            with (
                self.subTest(section=section, name=name, field=field, value=value),
                tempfile.TemporaryDirectory() as td,
            ):
                candidate = copy.deepcopy(original)
                candidate[section][name][field] = value
                path = Path(td) / "dependencies.json"
                path.write_text(json.dumps(candidate), encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_lock(path)

        with tempfile.TemporaryDirectory() as td:
            candidate = copy.deepcopy(original)
            candidate["commit"] = "not-a-commit"
            path = Path(td) / "dependencies.json"
            path.write_text(json.dumps(candidate), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_lock(path)

        for invalid_revision in (None, False, True, 0, -1, "1"):
            with self.subTest(revision=invalid_revision), tempfile.TemporaryDirectory() as td:
                candidate = copy.deepcopy(original)
                if invalid_revision is None:
                    candidate.pop("revision", None)
                else:
                    candidate["revision"] = invalid_revision
                path = Path(td) / "dependencies.json"
                path.write_text(json.dumps(candidate), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "revision"):
                    load_lock(path)

    def test_lock_rejects_git_pins_with_a_tarball_parent(self) -> None:
        candidate = self.lock_with_test_pins()
        candidate["dependencies"]["fixture_child"]["pinFrom"]["parent"] = "libiconv"
        candidate["dependencies"]["fixture_child"]["targets"] = ["android-arm64-v8a"]
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "lock.json"
            path.write_text(json.dumps(candidate), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "parent must be a Git repository"):
                load_lock(path)

    def test_lock_rejects_submodule_traversal_unknown_parents_overlaps_and_cycles(
        self,
    ) -> None:
        original = self.lock_with_test_pins()
        for invalid in (
            "../outside",
            "/outside",
            "dir/../../outside",
            "dir\\outside",
            ".complete.json",
        ):
            with self.subTest(path=invalid), tempfile.TemporaryDirectory() as td:
                candidate = copy.deepcopy(original)
                candidate["dependencies"]["fixture_child"]["pinFrom"]["path"] = invalid
                path = Path(td) / "lock.json"
                path.write_text(json.dumps(candidate), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "Unsafe submodule path"):
                    load_lock(path)

        for case, error in (
            ("missing_parent", "Invalid pinned dependency parent"),
            ("cycle", "Cyclic pinned dependencies"),
            ("overlap", "Overlapping submodule paths"),
        ):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as td:
                candidate = copy.deepcopy(original)
                if case == "missing_parent":
                    candidate["dependencies"]["fixture_child"]["pinFrom"]["parent"] = (
                        "missing"
                    )
                elif case == "cycle":
                    candidate["dependencies"]["mpv"]["pinFrom"] = {
                        "type": "gitlink",
                        "parent": "fixture_child",
                        "path": "recursive",
                    }
                else:
                    candidate["dependencies"]["fixture_peer"]["pinFrom"]["path"] = (
                        "fixture/child/nested"
                    )
                path = Path(td) / "lock.json"
                path.write_text(json.dumps(candidate), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, error):
                    load_lock(path)

    def test_invalid_config_shapes_fail_with_value_error(self) -> None:
        for raw in ([], None, {}, {"commit": None}):
            with self.subTest(raw=raw), tempfile.TemporaryDirectory() as td:
                path = Path(td) / "input.json"
                path.write_text(json.dumps(raw), encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_lock(path)
                with self.assertRaises(ValueError):
                    load_profiles(path)

    def test_https_validation_requires_an_actual_host_and_rejects_control_characters(
        self,
    ) -> None:
        for url in (
            "https:///missing",
            "https://",
            "https://host/with\x00null",
            "https://host/with space",
            "http://host/file",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                validate_https_url(url, "test")
        validate_https_url("https://host.example/archive?revision=custom", "test")

    def test_valid_custom_versions_and_profile_options_remain_supported(self) -> None:
        original = copy.deepcopy(load_lock().raw)
        original["dependencies"]["mpv"]["version"] = "0.42.0-custom"
        original["toolchains"]["windows"]["version"] = "custom-build"
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "lock.json"
            path.write_text(json.dumps(original), encoding="utf-8")
            self.assertEqual(
                load_lock(path).dependencies["mpv"].version, "0.42.0-custom"
            )
            profiles = json.loads((ROOT / "targets.json").read_text(encoding="utf-8"))
            profiles["linux-x64"]["ffmpeg"].append("--extra-cflags=-O2 -fPIC")
            path.write_text(json.dumps(profiles), encoding="utf-8")
            self.assertIn(
                "--extra-cflags=-O2 -fPIC", load_profiles(path)["linux-x64"].ffmpeg
            )

    def test_tarball_dependency_validation(self) -> None:
        original = copy.deepcopy(load_lock().raw)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "lock.json"
            path.write_text(json.dumps(original), encoding="utf-8")
            self.assertIsNone(load_lock(path).dependencies["libiconv"].commit)
            self.assertIsNotNone(load_lock(path).dependencies["libiconv"].url)

            bad_cases = (
                {"url": "http://ftp.gnu.org/libiconv.tar.gz"},
                {"repository": "https://example.com/libiconv.git"},
                {"commit": "a" * 40},
                {"stripPrefix": None},
                {"stripPrefix": "../escape"},
                {"stripPrefix": "a/b"},
            )
            for mutation in bad_cases:
                with self.subTest(mutation=mutation):
                    candidate = copy.deepcopy(original)
                    if mutation == {"stripPrefix": None}:
                        candidate["dependencies"]["libiconv"].pop("stripPrefix")
                    else:
                        candidate["dependencies"]["libiconv"].update(mutation)
                    path.write_text(json.dumps(candidate), encoding="utf-8")
                    with self.assertRaises(ValueError):
                        load_lock(path)

    def test_build_config_validation(self) -> None:
        cfg = load_build_config(ROOT / "build-config.json")
        self.assertEqual(cfg.toolchain.lto, "full")
        self.assertEqual(
            cfg.toolchain.meson_options, ("debug=false", "b_ndebug=true")
        )
        self.assertIn("-fno-math-errno", cfg.toolchain.common_cflags)
        self.assertIn("-Wl,--lto-O2", cfg.toolchain.common_ldflags)
        self.assertEqual(cfg.verify.max_glibc_version, (2, 43))
        for flag in ("-Wl,-z,relro", "-Wl,-z,now", "-Wl,-z,pack-relative-relocs"):
            self.assertIn(flag, cfg.toolchain.systems["linux"].ldflags)

        def mutate(fn):
            data = copy.deepcopy(cfg.raw)
            fn(data)
            return data

        bad_configs = (
            mutate(lambda d: d["toolchain"].__setitem__("lto", "invalid")),
            mutate(lambda d: d["toolchain"].pop("mesonOptions")),
            mutate(lambda d: d["toolchain"].__setitem__("mesonOptions", "debug=false")),
            mutate(lambda d: d["toolchain"].__setitem__("mesonOptions", [])),
            mutate(lambda d: d["toolchain"].__setitem__("mesonOptions", ["debug"])),
            mutate(lambda d: d["toolchain"].__setitem__("mesonOptions", ["debug="])),
            mutate(
                lambda d: d["toolchain"].__setitem__("mesonOptions", ["debug=false\n"])
            ),
            mutate(lambda d: d["ffmpeg"].pop("encoders")),
            mutate(lambda d: d["ffmpeg"].__setitem__("encoders", None)),
            mutate(lambda d: d["ffmpeg"].__setitem__("encoders", "png")),
            mutate(lambda d: d["ffmpeg"].__setitem__("encoders", [])),
            mutate(lambda d: d["ffmpeg"].__setitem__("encoders", [""])),
            mutate(lambda d: d["optimizationTiers"].__setitem__("dav1d", "O9")),
            mutate(lambda d: d["optimizationTiers"].pop("libass")),
            mutate(lambda d: d["recipes"].pop("mpv")),
            mutate(lambda d: d["recipes"].__setitem__("fontconfig", [])),
            mutate(lambda d: d["recipes"]["libplacebo"].pop("windows")),
            mutate(lambda d: d["recipes"].__setitem__("dav1d", {"options": []})),
            mutate(lambda d: d["recipes"].__setitem__("dav1d", [])),
            mutate(lambda d: d["recipes"].__setitem__("uchardet", [])),
            mutate(lambda d: d["recipes"]["uchardet"].pop("x86_64")),
            mutate(lambda d: d["toolchain"]["march"].pop("aarch64")),
            mutate(lambda d: d["toolchain"]["systems"].pop("linux")),
            mutate(lambda d: d["verify"].__setitem__("maxGlibcVersion", [2])),
            mutate(lambda d: d["verify"].__setitem__("maxGlibcVersion", [2, 44])),
            mutate(
                lambda d: d["update"]["shadercDeps"][0].__setitem__(
                    "repository", "http://example.com/repo.git"
                )
            ),
            mutate(lambda d: d["patches"].__setitem__("freetypeDisabledModules", [])),
        )
        for candidate in bad_configs:
            with self.subTest(candidate=candidate), tempfile.TemporaryDirectory() as td:
                path = Path(td) / "build-config.json"
                path.write_text(json.dumps(candidate), encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_build_config(path)

    def test_png_is_the_only_default_ffmpeg_encoder(self) -> None:
        config = load_build_config()
        self.assertEqual(config.ffmpeg.encoders, ("png",))

    def test_export_configuration_cannot_drop_runtime_apis(self) -> None:
        original = load_build_config().raw
        for omitted in MINIMUM_MPV_EXPORTS:
            with self.subTest(omitted=omitted), tempfile.TemporaryDirectory() as td:
                candidate = copy.deepcopy(original)
                candidate["verify"]["requiredMpvExports"].remove(omitted)
                path = Path(td) / "build-config.json"
                path.write_text(json.dumps(candidate), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "required runtime APIs"):
                    load_build_config(path)

    def test_arch_cflags_optional_mapping_is_strict_when_present(self) -> None:
        original = load_build_config().raw
        for value in (
            None, True, [], "-fno-plt", {"x86_64": None},
            {"x86_64": ["-fno-plt\n-fPIC"]}, {"x86_64": [""]},
            {"riscv64": ["-fno-plt"]}, {"x86_64": "-fno-plt"},
        ):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as td:
                candidate = copy.deepcopy(original)
                candidate["toolchain"]["systems"]["linux"]["archCflags"] = value
                path = Path(td) / "build-config.json"
                path.write_text(json.dumps(candidate), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "archCflags"):
                    load_build_config(path)
        for value in ({}, {"x86_64": []}):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as td:
                candidate = copy.deepcopy(original)
                candidate["toolchain"]["systems"]["linux"]["archCflags"] = value
                path = Path(td) / "build-config.json"
                path.write_text(json.dumps(candidate), encoding="utf-8")
                self.assertEqual(
                    load_build_config(path).toolchain.systems["linux"].arch_cflags,
                    {arch: tuple(flags) for arch, flags in value.items()},
                )

    def test_export_configuration_can_require_additional_public_apis(self) -> None:
        candidate = copy.deepcopy(load_build_config().raw)
        candidate["verify"]["requiredMpvExports"] = sorted(MINIMUM_MPV_EXPORTS)
        candidate["verify"]["requiredMpvExports"].append("mpv_request_log_messages")
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "build-config.json"
            path.write_text(json.dumps(candidate), encoding="utf-8")
            self.assertIn(
                "mpv_request_log_messages",
                load_build_config(path).verify.required_mpv_exports,
            )


if __name__ == "__main__":
    unittest.main()
