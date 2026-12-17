# libmpv-build: Agent Guide

Builds the libmpv runtime with the stdlib-only `libmpv_build` package (`python3 -m libmpv_build <build|container-image|package|verify|update|release-notes>`). User-facing usage lives in `README.md`.

## Layout

| Path                | Owns                                                                                                                                   |
| ------------------- | -------------------------------------------------------------------------------------------------------------------------------------- |
| `libmpv_build/`     | CLI, config/snapshot loading, sources, toolchains, recipes, DAG builder, verify, package, update, notes                                |
| `build-config.json` | Single source of truth for flags, optimization tiers, recipe options, FFmpeg whitelists, patch anchors, update pins, verify allowlists |
| `dependencies.json` | `mpv` `commit`, `revision` (`-r<N>`), toolchains, per-dependency `commit`/`date` snapshots (no `release`/`sha256` locks)               |
| `targets.json`      | Per-target platform parameters and configure options                                                                                   |
| `patches/`          | Android/desktop export maps and the Android decoder Surface release patch                                                              |
| `licenses/`         | Third-party licenses                                                                                                                   |
| `tests/`            | Pure-stdlib unit tests                                                                                                                 |
| `Dockerfile`        | Ubuntu 26.04 build image                                                                                                               |

Keep the package stdlib-only. Implement the current contract directly; no compatibility shims, migrations or guards for removed implementations.

## Product Invariants

- Targets are exactly `android-arm64-v8a`, `android-x86_64`, `windows-x64`, `linux-x64`
- Android: API 28+, 16 KiB `PT_LOAD` alignment, RELR packing, `av_jni_set_java_vm` exported
- Linux: glibc ≤ 2.43; Full RELRO and `DT_RELR`; Wayland compiled against fixed `wayland 1.26.0` + `wayland-protocols 1.50` while linking Ubuntu 26.04's system `libwayland-*` 1.24.0 without compat patches
- Statically link all third-party libraries; depend only on system graphics/audio interfaces. Windows `libass` uses DirectWrite without `fontconfig`; `libxml2` is linked everywhere for FFmpeg MPEG-DASH
- Export only `mpv_*` (plus `av_jni_set_java_vm` on Android)
- Optimization: `-O3` for `zlib-ng`/`dav1d`; `-O2` for `ffmpeg`/`libass`/`libplacebo`/`mpv`; `-Os` for `freetype`/`harfbuzz`; `-Oz` for everything else. Full LTO everywhere except build-only `wayland`. Flags are defined in `build-config.json` (`-march=x86-64-v2`/`armv8-a`, `-fno-math-errno`, `-fvisibility=hidden` except Android FFmpeg, `-fno-plt` on x86_64 ELF)
- No C++ exceptions/RTTI in `uchardet`/`libplacebo`/`shaderc`; skip `fribidi`'s CLI; strip symbols, emit no debug archives
- Preserve stream callbacks, curated FFmpeg software decoding, ASS + `uchardet`/`iconv`, HLS + MPEG-DASH, NVDEC/CUVID (desktop), AAudio (Android), `screenshot-raw`, and platform rendering/audio backends
- `vulkan-headers` is build-only (libplacebo stubs); the Vulkan runtime backend stays disabled

## Build, Verify and Package Rules

- All targets build in the Ubuntu 26.04 container; host `build`/`package`/`verify` launch it, and in-container runs compile directly
- Default builds pull upstream tracking branches; `--mpv-commit` overrides `mpv` without touching `dependencies.json`
- `update` refreshes tracking snapshots: `revision` resets to `1` on `mpv` change, increments on other changes, or takes `--revision`
- `dist` cleanup removes old commits and the selected targets' outputs only, so single-target builds can run in parallel; `--all` cleans once
- `verify` gates packaging and must never be weakened or made skippable. Allowlists in `config.py` change only with a concrete reason, never to make a build pass
- Stale or incomplete `build-info.json` requires a rebuild, not a bypass
- Assemble prefixes with independent `shutil.copy2()` copies, isolated from dependency stages

## Workflow

1. Read the relevant module and its tests before changing build logic
2. Make the smallest change that keeps the invariants
3. Update tests and `README.md` when behavior or usage changes
4. Run `python3 -m unittest discover -s tests -v`; run `build --target <t>` when recipes, toolchains or packaging change, and report skipped checks with reasons

## Safety

- Never publish, tag, release or push without explicit user authorization
- Never run `git reset`, `git restore` or `git stash`, or discard others' work
