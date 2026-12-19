# libmpv-build

基于上游最新源码构建精简、静态链接的 libmpv 运行库，构建系统仅使用 Python 标准库。

```sh
python3 -m libmpv_build <build|container-image|package|verify|update|release-notes> [options]
```

## 交付目标

| 目标                | 运行库         | 最低条件                                     | 系统后端                                                                          |
| ------------------- | -------------- | -------------------------------------------- | --------------------------------------------------------------------------------- |
| `android-arm64-v8a` | `libmpv.so`    | API 28+，ARMv8-A，16 KiB 对齐                | GLES、MediaCodec、AAudio、AudioTrack                                              |
| `android-x86_64`    | `libmpv.so`    | API 28+，x86-64-v2，16 KiB 对齐              | GLES、MediaCodec、AAudio、AudioTrack                                              |
| `windows-x64`       | `libmpv-2.dll` | Windows 10 x64 / UCRT，x86-64-v2             | D3D11、OpenGL、NVDEC/CUDA、WASAPI、DirectWrite                                    |
| `linux-x64`         | `libmpv.so.2`  | glibc ≤ 2.43（Ubuntu 26.04 基线），x86-64-v2 | OpenGL/EGL、X11、Wayland（含 dmabuf）、VAAPI、VDPAU、NVDEC/CUDA、PulseAudio、ALSA |

每个目标输出确定性 ZIP `dist/libmpv-<short_hash>-r<revision>-<target>.zip`（内含单个已 strip 的运行库），摘要写入 `dist/SHA256SUMS`。

- 第三方库全部静态链接，仅依赖系统图形/音频接口；对外只导出 `mpv_*`（Android 额外导出 `av_jni_set_java_vm`）
- 功能：stream callback、精简 FFmpeg 解码/解复用白名单、ASS 字幕 + `uchardet`/`iconv`、HLS + MPEG-DASH、`screenshot-raw` 和 `screenshot-to-file` PNG 截图
- FFmpeg 仅开放 PNG 编码器，沿用静态 zlib，不开放其他编码器或封装器。`screenshot-to-file` 在 MPV 工作线程完成颜色转换与 PNG 编码，释放播放核心锁；应用可直接保存 PNG，无需重复转换和编码
- Windows 的 `libass` 使用 DirectWrite，不启用 `fontconfig`；Linux 基于固定版本 `wayland 1.26.0`（仅 scanner 与头文件）和 `wayland-protocols 1.50` 编译，链接系统 `libwayland-*`
- `vulkan-headers` 仅作 libplacebo 的编译期依赖，Vulkan 运行时后端关闭
- 优化等级：`zlib-ng`/`dav1d` 用 `-O3`，`ffmpeg`/`libass`/`libplacebo`/`mpv` 用 `-O2`，`freetype`/`harfbuzz` 用 `-Os`，其余用 `-Oz`；统一 Full LTO。完整编译/链接参数见 `build-config.json`

## 依赖版本

`dependencies.json` 记录 `mpv` 提交（`commit`）、修订号（`revision`）及各依赖的 `commit`/`date` 快照，不做 `sha256` 锁定。

- 跟踪上游分支：`mpv`、`ffmpeg`、`libplacebo`、`libass`、`dav1d`、`shaderc`、`spirv-cross`、`nv-codec-headers`、`vulkan-headers`（含动态子模块/`DEPS`）
- 按版本记录：`zlib-ng`、`freetype`、`fribidi`、`harfbuzz`、`libunibreak`、`libxml2`、`fontconfig`、`uchardet`、`win-iconv`、`libiconv`、`wayland`、`wayland-protocols`
- 工具链：Android NDK、llvm-mingw UCRT、Ubuntu 26.04 容器（Clang/LLD）

## 构建

需要 Linux 宿主、Docker 与 Python 3.11+。`build` 自动在 Ubuntu 26.04 容器中执行，首次运行需联网，之后复用 `.cache/`。

```sh
python3 -m libmpv_build build --all                    # 全部目标
python3 -m libmpv_build build --target linux-x64       # 单个目标
python3 -m libmpv_build container-image                # 预先准备构建镜像
```

| 参数                     | 说明                                                       |
| ------------------------ | ---------------------------------------------------------- |
| `--target <t>` / `--all` | 单个目标或全部目标，二选一                                 |
| `--mpv-commit REF`       | 指定 `mpv` 提交或引用（默认上游 `master`），不修改快照文件 |
| `--ndk DIR`              | 使用本机 NDK（默认扫描 `$ANDROID_HOME/ndk/*`，否则下载）   |
| `--toolchain DIR`        | 使用本机 llvm-mingw UCRT 工具链                            |
| `--verify-cache`         | 对源码/工具链缓存执行全量哈希校验                          |

- 镜像按 `Dockerfile` 与基础镜像配置复用，缺失时自动构建为 `libmpv-build:local-YYYYMMDDHHMM`
- 各依赖按 DAG 身份独立缓存于 `build/<target>/stages/`，只改 `mpv` 或 `ffmpeg` 时前置库直接复用
- 每次构建前清理 `dist/` 中的旧提交与所选目标的旧产物；单目标构建互不影响，可并行运行

## 校验与打包

`build` 结束时自动校验并打包，也可单独运行：

```sh
python3 -m libmpv_build verify --target linux-x64 --path dist/libmpv-<hash>-r1-linux-x64.zip
python3 -m libmpv_build package --target linux-x64 --prefix build/linux-x64/prefix [--output DIR]
```

| 目标    | 检查                                                                       |
| ------- | -------------------------------------------------------------------------- |
| 全部    | 架构正确、仅导出 `mpv_*`、`include/mpv/*.h` 完整                           |
| Android | 16 KiB `PT_LOAD` 对齐、导出 `av_jni_set_java_vm`、`DT_NEEDED` 白名单、RELR |
| Linux   | `GLIBC` ≤ 2.43、`DT_NEEDED` 白名单、`ctypes` 装载初始化冒烟测试            |
| Windows | PE32+ AMD64、系统 DLL 导入白名单                                           |

打包前校验 `build-info.json` 中记录的编译输入与库/头文件摘要，不一致时需重新构建。ZIP 时间戳取自 `SOURCE_DATE_EPOCH`（默认 `0`）。

## 快照更新与发布说明

```sh
python3 -m libmpv_build update                    # 预览上游快照变化
python3 -m libmpv_build update --write --commit   # 写入 dependencies.json 并提交
python3 -m libmpv_build release-notes --output release-notes.md
```

`mpv` 提交变化时 `revision` 重置为 `1`，其他依赖变化时自增，也可用 `--revision N` 指定。`release-notes` 可通过 `--build-info FILE...` 使用实际构建记录的依赖版本。

## CI

`.github/workflows/build.yml` 每日 UTC 20:30 同步快照并构建四个目标，有更新且全部校验通过时发布 Release（tag 为 `<short_hash>-r<revision>`）。手动触发参数：

| 参数         | 说明                                                                       |
| ------------ | -------------------------------------------------------------------------- |
| `update`     | 更新、提交并推送依赖快照（默认关闭）                                       |
| `build`      | `always`（默认）/ `never` / `only build after updates`                     |
| `publish`    | `always` / `never`（默认）/ `only publish after updates`，要求四目标均成功 |
| `mpv_commit` | 指定提交 SHA、分支或标签，留空跟踪最新 `master`；此时不更新快照            |

## 开发

修改构建逻辑后运行：

```sh
python3 -m unittest discover -s tests -v
```

## 许可证

见 [LICENSE](LICENSE)，第三方组件许可证见 `licenses/`。
