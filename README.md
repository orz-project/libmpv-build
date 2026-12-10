# libmpv-build

基于上游最新源码构建精简静态链接的 libmpv 运行库，使用纯 Python 标准库实现。

```sh
python3 -m libmpv_build <build|container-image|package|verify|update|release-notes> [options]
```

## 交付目标

| 目标 | 运行库 | 最低条件 | 保留的系统后端 |
| --- | --- | --- | --- |
| `android-arm64-v8a` | `libmpv.so` | API 28+，ARMv8-A，16 KiB ELF 对齐，RELR 重定位压缩 | GLES、MediaCodec、AAudio、AudioTrack |
| `android-x86_64` | `libmpv.so` | API 28+，x86-64-v2，16 KiB ELF 对齐，RELR 重定位压缩 | GLES、MediaCodec、AAudio、AudioTrack |
| `windows-x64` | `libmpv-2.dll` | Windows 10 x64 / UCRT，x86-64-v2 | D3D11、OpenGL、NVDEC/CUDA、WASAPI、DirectWrite |
| `linux-x64` | `libmpv.so.2` | glibc ≤ 2.43（Ubuntu 26.04 基线），x86-64-v2 | OpenGL/EGL、X11、Wayland（`egl-wayland`、`dmabuf-wayland`）、VAAPI、VDPAU、NVDEC/CUDA、PulseAudio、ALSA |

每个目标输出确定性 ZIP `dist/libmpv-<short_hash>-r<revision>-<target>.zip`，内含单个已 strip 的运行库，摘要记录在 `dist/SHA256SUMS` 中。`short_hash` 为本次构建的 `mpv` 提交短哈希，`revision` 从快照继承，`mpv` 提交变化时重置为 `1`。

- 第三方库全部静态链接进运行库，仅依赖各平台的系统图形/音频接口。Windows 上 `libass` 使用 DirectWrite，`libxml2` 全平台仅启用精简解析供 FFmpeg MPEG-DASH 与 Android/Linux `fontconfig` 使用
- `zlib-ng`、`dav1d` 使用 `-O3`，`ffmpeg`、`libass`、`libplacebo`、`mpv` 使用 `-O2`，`freetype`、`harfbuzz` 使用 `-Os`，其余第三方库（含 `shaderc`、`spirv-cross`）使用 `-Oz`。统一启用 Full LTO（`-flto=full`、`-Wl,--lto-O2`），仅生成主机工具与头文件的 `wayland` 跳过 LTO
- 通用编译参数包括 `-fno-math-errno`、`-fvisibility=hidden`（Android FFmpeg 保留 `av_jni_set_java_vm` 导出时除外）、`-fno-semantic-interposition` 与 `--icf=safe`。x86_64 ELF 启用 `-fno-plt`，Linux 启用 Full RELRO（`-Wl,-z,relro,-z,now`）与 `DT_RELR`（`-Wl,-z,pack-relative-relocs`）。`uchardet`/`libplacebo`/`shaderc` 关闭 C++ 异常与 RTTI，`fribidi` 跳过未使用的 CLI 工具
- 保留 stream callback、主流与经典全覆盖的精简 FFmpeg 解码/解复用白名单、ASS 字幕 + `uchardet` 自动编码检测（Windows 用 `win-iconv`，Android 静态合入 GNU `libiconv`）、HLS + MPEG-DASH、`screenshot-raw` 及各平台渲染/音频后端。Linux 启用 `drm` 以编入 VAAPI 的 EGL DMA-BUF 互操作，并通过前缀构建固定版本的 `wayland 1.26.0`（仅保留 `wayland-scanner` 与头文件）和 `wayland-protocols 1.50` 启用完整 Wayland/EGL/dmabuf/VAAPI 支持，直接链接 Ubuntu 26.04 系统 `libwayland-*`（1.24.0）、`libdrm.so.2` 与 `libdisplay-info.so.3`
- 对外仅导出 `mpv_*` 符号（Android 额外导出 `av_jni_set_java_vm`）

四平台保留 `vulkan-headers` 作为 libplacebo 占位实现的编译期依赖，Vulkan 运行时后端关闭。

## 依赖版本策略

`dependencies.json` 顶层 `commit` 记录 `mpv` 提交快照，`revision` 记录同提交下从 `1` 起算的修订号。各依赖通过 `commit` 与 `date` 记录源码快照，归档源码与工具链按 URL 标识缓存。

| 类别 | 内容 |
| --- | --- |
| 工具链 | Android NDK（满足 API 28+ 即可）、llvm-mingw UCRT、Ubuntu 26.04 容器（Clang/LLD，保持 glibc 2.43 基线） |
| 构建工具 | 容器自带 `clang`/`lld`、`cmake`，以及 `meson`、`ninja`（不强制版本或哈希锁定） |
| 跟踪上游 `master`/`main` | `mpv`、`ffmpeg`、`libplacebo`（含动态子模块）、`libass`、`dav1d`、`shaderc`（`DEPS` 包含 `glslang`、`spirv-headers`、`spirv-tools`）、`spirv-cross`、`nv-codec-headers`、`vulkan-headers` |
| 按版本记录（无 `sha256` 锁定） | `zlib-ng`、`freetype`（含 `freetype_dlg`）、`fribidi`、`harfbuzz`、`libunibreak`、`libxml2`、`fontconfig`、`uchardet`、`win-iconv`、`libiconv`、`wayland`（1.26.0，仅 scanner+头文件）、`wayland-protocols`（1.50） |

## 构建

### 环境要求

- Linux 宿主
- Docker，宿主上的 `build` 自动启动 Ubuntu 26.04 容器
- 首次构建需联网拉取上游源码与工具链，之后命中 `.cache/`

### 常用命令

```sh
# 构建全部四个目标
python3 -m libmpv_build build --all

# 指定特定 mpv 提交/引用构建（不修改 dependencies.json）
python3 -m libmpv_build build --target linux-x64 --mpv-commit <commit_or_ref>

# 单目标构建
python3 -m libmpv_build build --target linux-x64
python3 -m libmpv_build build --target windows-x64
python3 -m libmpv_build build --target android-x86_64
```

`build` 复用与当前 `Dockerfile` 和 Linux 基础镜像匹配的本地镜像。缺少匹配镜像时自动构建，命名为 `libmpv-build:local-YYYYMMDDHHMM`。

提前准备镜像可运行以下命令，同样优先复用匹配镜像。

```sh
python3 -m libmpv_build container-image
```

### `build` 参数

| 参数 | 说明 |
| --- | --- |
| `--target <t>` / `--all` | 单个目标或全部目标，二选一 |
| `--ndk DIR` | 使用支持 API 28+ 的本机 NDK，容器内以只读方式挂载 |
| `--toolchain DIR` | 使用本机 llvm-mingw UCRT 工具链 |
| `--verify-cache` | 对源码/工具链缓存执行全量树校验 |
| `--mpv-commit REF` | 指定 `mpv` 提交 SHA 或引用构建，不指定时默认拉取上游 `refs/heads/master` 最新提交 |

构建容器根据 CPU affinity、cpuset 和 cgroup v1/v2 配额计算可用并行度，取最严格限制，非整数配额向上取整且至少运行一个任务。该预算统一用于编译、安装、LLD 线程及 Full LTO 代码生成分区，并记录在最终 `mpv` 缓存标识和构建元数据中。

未指定 `--ndk` 时，扫描 `$ANDROID_HOME/ndk/*`，按数字版本选择支持 API 28+ 的最高版本并只读挂载。本地没有合适 NDK 时，在容器内下载配置的工具链。

### 增量缓存

- 每个依赖按 DAG 上游身份哈希独立缓存在 `build/<target>/stages/<dep>/<dep_id>`，通过 `DESTDIR` 隔离安装，再干净拼装出 `prefix/`。只修改 `mpv` 或 `ffmpeg` 时，前置库直接复用缓存
- 拼装前缀时，所有文件统一使用 `shutil.copy2()` 独立拷贝，保留时间戳与权限。前缀内文件及供最终链接前重写的 `.pc` 元数据均与依赖缓存隔离
- 源码与工具链解包缓存默认校验元数据清单，`--verify-cache` 执行全量哈希校验

### `dist` 清理

每次构建前自动清理 `dist/`，删除旧提交产物和所选目标的上一份输出，并重写 `SHA256SUMS`。单目标构建保留当前产物标识下其他目标的输出，以便并行构建。`--all` 持有全目标构建锁，只清理一次。

## 校验与打包

`build` 结束时自动校验并打包。独立的 `package`、`verify` 同样自动进入构建容器，Linux 校验包含装载和初始化冒烟测试。

```sh
# 校验运行库文件或交付 ZIP
python3 -m libmpv_build verify --target linux-x64 --path dist/libmpv-6a98198-r1-linux-x64.zip

# 对已构建的 prefix 重新打包
python3 -m libmpv_build package --target linux-x64 --prefix build/linux-x64/prefix
```

独立打包支持 `--output DIR`、`--strip TOOL`，以及仓库外的 prefix 和输出路径。仓库外的输入 prefix 只读挂载，容器使用宿主 UID/GID。

`verify` 执行以下检查。

| 目标 | 检查 |
| --- | --- |
| 全部 | ELF/PE 架构正确，导出限于公开的 `mpv_*` 符号和 Android JNI 接口 |
| Android | `PT_LOAD` 16 KiB 对齐，导出 `av_jni_set_java_vm`，`DT_NEEDED` 系统库白名单，API 28 使用 Android RELR 重定位标签 |
| Linux | 所需 `GLIBC` 符号版本 ≤ 2.43，`DT_NEEDED` 白名单，通过 `ctypes` 装载并初始化 |
| Windows | PE32+ AMD64 DLL，系统 DLL 导入白名单，公开 API 导出直接指向命名函数 |

`build-config.json` 可增加必须导出的公共 API，至少覆盖应用依赖的 stream callback、render callback、命令结果等最低运行契约。

`package` 校验构建记录并保证交付一致性。

- 打包强制检查构建产物头文件完整性，并执行 Linux 装载初始化冒烟测试
- `build-info.json` 绑定编译输入身份、实际安装的库与头文件 SHA-256。输入身份或产物摘要不匹配时必须重新构建
- 打包期间输入发生变化即中止，并保留上一次成功的产物。ZIP 时间戳取自 `SOURCE_DATE_EPOCH`（默认 `0`）
- 独立 `package` 与同目标 `build` 共用同一把构建锁
- 构建或打包进程加载配置后若 `build-config.json` 变化，立即拒绝操作，需启动新进程重新加载配置

## 快照更新与发布说明

`update` 默认预览上游快照变化，`--write` 写入 `dependencies.json`，`--commit` 提交更新。

```sh
python3 -m libmpv_build update                    # 解析上游最新跟踪分支快照
python3 -m libmpv_build update --write --commit   # 写入 dependencies.json 快照并提交
python3 -m libmpv_build release-notes --output release-notes.md
```

- 更新涵盖跟踪分支与动态子模块/`DEPS`。`mpv` 提交变化时重置 `revision` 为 `1`，仅其他依赖或工具链变化时自增，也可通过 `--revision N` 手动指定。`--mpv-commit REF` 可解析特定提交或引用，并保留原快照文件。
- `release-notes` 根据当前快照、`SHA256SUMS` 与基线快照生成 Markdown 发布说明。

## CI

工作流位于 `.github/workflows/build.yml`。

| 触发 | 行为 |
| --- | --- |
| `pull_request` | 运行单元测试 |
| `schedule`（每日 UTC 20:30，北京时间次日 04:30） | 同步上游快照并推送，随后构建四个目标，有更新且构建校验全部通过时发布 Release |
| `workflow_dispatch` | 通过 `update`、`build`、`publish` 分别控制快照更新、构建和发布。可选填写 `mpv_commit`，留空则跟踪最新 `master` |

| 手动参数 | 行为 |
| --- | --- |
| `update` | 默认关闭，勾选后更新、提交并推送依赖快照 |
| `build` | `always`（默认）每次构建，`never` 跳过构建，`only build after updates` 仅在快照有更新时构建 |
| `publish` | `always` 每次发布，`never`（默认）跳过发布，`only publish after updates` 仅在快照有更新时发布。发布要求四个目标构建和校验成功 |

关闭 `update` 或填写 `mpv_commit` 时保留原快照，`only build after updates` 会跳过构建。所有运行先执行单元测试，Release tag 为 `<short_hash>-r<revision>`。

## 仓库结构

| 路径 | 内容 |
| --- | --- |
| `libmpv_build/` | 构建系统：CLI、配置与快照加载、源码与工具链、配方、DAG 构建、校验、打包、更新 |
| `build-config.json` | 编译/链接参数、分层优化等级、各依赖配方选项、FFmpeg 裁剪白名单、源码补丁与校验白名单配置 |
| `dependencies.json` | 顶层 `commit` 及各依赖/工具链快照（无 `release` 与 `sha256` 锁定） |
| `targets.json` | 各目标的平台参数与 configure 选项 |
| `patches/` | Android / 桌面端导出符号表 |
| `licenses/` | 第三方许可证 |
| `tests/` | 纯标准库单元测试 |
| `Dockerfile` | Ubuntu 26.04 构建镜像 |

## 开发

需要 Python 3.11 及以上版本，修改构建逻辑后运行单元测试。

```sh
python3 -m unittest discover -s tests -v
```

## 许可证

见 [LICENSE](LICENSE)，第三方组件许可证见 `licenses/`。
