# libmpv-build

基于上游最新源码构建精简静态链接的 libmpv 运行库。构建系统是纯 Python 标准库实现的 `libmpv_build` 包，统一入口为：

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

每个目标输出一个确定性 ZIP：`dist/libmpv-<short_hash>-r<revision>-<target>.zip`（`<short_hash>` 为本次构建的 `mpv` 提交短哈希，`<revision>` 来自 `dependencies.json` 顶层 `revision`），内含单个已 strip 的运行库，并在 `dist/SHA256SUMS` 中记录摘要。

- 第三方库全部静态链接进运行库，仅依赖各平台的系统图形/音频接口；Windows 上 `libass` 使用 DirectWrite（不带 `fontconfig`），`libxml2` 全平台仅启用精简解析供 FFmpeg MPEG-DASH 与 Android/Linux `fontconfig` 使用
- 分层优化 + Full LTO：`zlib-ng`、`dav1d` 使用 `-O3`，`ffmpeg`、`libass`、`libplacebo`、`mpv` 使用 `-O2`，`freetype`、`harfbuzz` 使用 `-Os`，其余第三方库（含 `shaderc`、`spirv-cross`）使用 `-Oz`，统一启用 Full LTO（`-flto=full` 与 `-Wl,--lto-O2`，仅生成主机工具与头文件的 `wayland` 跳过 LTO）、`-fno-math-errno`、`-fvisibility=hidden`（Android FFmpeg 为保留 `av_jni_set_java_vm` 导出除外）、`-fno-semantic-interposition` 与 `--icf=safe`；x86_64 ELF（`linux-x64` 与 `android-x86_64`）启用 `-fno-plt`，Linux 启用 Full RELRO（`-Wl,-z,relro,-z,now`）与 `DT_RELR`（`-Wl,-z,pack-relative-relocs`），`uchardet`/`libplacebo`/`shaderc` 关闭 C++ 异常与 RTTI，`fribidi` 跳过未使用的 CLI 工具，且 x86_64 专属参数（`dav1d` `stack_alignment=16`、`uchardet` `CHECK_SSE2`）仅对 `x86_64` 生效
- 发布策略由 `build-config.json` 统一控制：通用 `-DNDEBUG` 配合 Meson 的 `debug=false`、`b_ndebug=true` 关闭调试信息、普通开发断言和 mpv TA 内存调试，保留独立的 `mp_assert` 检查。CMake 将所选优化等级传入通用 C/C++ flags，避免 zlib-ng 将显式 `-O3` 降为 `-O2`；配方附加的 C++ 参数在平台初始化参数之后应用，确保 Android 上 `uchardet` 的异常与 RTTI 禁用设置生效，同时保留平台加固参数
- 保留 stream callback、主流与经典全覆盖的精简 FFmpeg 解码/解复用白名单、ASS 字幕 + `uchardet` 自动编码检测（Windows 用 `win-iconv`，Android 静态合入 GNU `libiconv`）、HLS + MPEG-DASH、`screenshot-raw` 及各平台渲染/音频后端；Linux 启用 `drm` 以编入 VAAPI 的 EGL DMA-BUF 互操作，并通过前缀构建固定版本的 `wayland 1.26.0`（仅保留 `wayland-scanner` 与头文件）和 `wayland-protocols 1.50` 启用完整 Wayland/EGL/dmabuf/VAAPI 支持，直接链接 Ubuntu 26.04 系统 `libwayland-*`（1.24.0）、`libdrm.so.2` 与 `libdisplay-info.so.3`
- 对外仅导出 `mpv_*` 符号（Android 额外导出 `av_jni_set_java_vm`）

Vulkan 后端保持关闭，但 libplacebo 的占位实现仍引用 Vulkan 公共类型，因此四平台保留 `vulkan-headers` 作为编译期依赖；它不增加运行库动态依赖。

## 依赖版本策略

`dependencies.json` 顶层 `commit` 记录 `mpv` 提交快照、`revision` 记录同提交下的扩展版本号（从 `1` 起算），各依赖的 `commit` 与 `date` 记录源码快照，归档源码与工具链按 URL 标识缓存。对齐官方 `mpv` 的 CI 构建策略：

| 类别 | 内容 |
| --- | --- |
| 工具链 | Android NDK（满足 API 28+ 即可）、llvm-mingw UCRT、Ubuntu 26.04 容器（Clang/LLD，保持 glibc 2.43 基线） |
| 构建工具 | 容器自带 `clang`/`lld`、`cmake`，以及 `meson`、`ninja`（不强制版本或哈希锁定） |
| 跟踪上游 `master`/`main` | `mpv`、`ffmpeg`、`libplacebo`（含动态子模块）、`libass`、`dav1d`、`shaderc`（含动态 `DEPS`：`glslang`、`spirv-headers`、`spirv-tools`）、`spirv-cross`、`nv-codec-headers`、`vulkan-headers` |
| 按版本记录（无 `sha256` 锁定） | `zlib-ng`、`freetype`（含 `freetype_dlg`）、`fribidi`、`harfbuzz`、`libunibreak`、`libxml2`、`fontconfig`、`uchardet`、`win-iconv`、`libiconv`、`wayland`（1.26.0，仅 scanner+头文件）、`wayland-protocols`（1.50） |

各目标的 configure 选项在 `targets.json` 中声明；第三方许可证位于 `licenses/`。

## 构建

### 环境要求

- Linux 宿主（`build` 拒绝在其他系统运行）
- Docker：全部四个目标都在 `ubuntu:26.04` 容器镜像中构建；宿主上的 `build` 自动启动容器
- 首次构建需联网拉取上游源码与工具链，之后命中 `.cache/`

### 常用命令

```sh
# 默认拉取上游最新 master/main 构建全部四个目标
python3 -m libmpv_build build --all

# 指定特定 mpv 提交/引用构建（不修改 dependencies.json）
python3 -m libmpv_build build --target linux-x64 --mpv-commit <commit_or_ref>

# 单目标构建
python3 -m libmpv_build build --target linux-x64
python3 -m libmpv_build build --target windows-x64
python3 -m libmpv_build build --target android-x86_64
```

宿主上的 `build` 查找并复用与当前 `Dockerfile` 内容和 Linux 基础镜像标识匹配的本地镜像（通过镜像 label 记录输入 SHA-256 摘要）；缺少匹配镜像时自动构建，并按分钟时间戳命名为 `libmpv-build:local-YYYYMMDDHHMM`（复用时保留原标签，不创建新标签）。

也可以提前准备镜像；`container-image` 同样优先复用匹配镜像：

```sh
python3 -m libmpv_build container-image
python3 -m libmpv_build build --target linux-x64
```

Docker 查询失败会直接报错，不会自动触发镜像构建。

### `build` 参数

| 参数 | 说明 |
| --- | --- |
| `--target <t>` / `--all` | 二选一：单个目标或全部目标 |
| `--ndk DIR` | 使用本机 NDK（须支持 API 28+）；容器内以只读方式挂载 |
| `--toolchain DIR` | 使用本机 llvm-mingw UCRT 工具链 |
| `--verify-cache` | 对源码/工具链缓存执行全量树校验 |
| `--mpv-commit REF` | 指定 `mpv` 提交 SHA 或引用构建，不指定时默认拉取上游 `refs/heads/master` 最新提交 |

构建自动使用全部可用逻辑 CPU。并行度在构建容器内根据当前进程的 CPU affinity（含 cpuset 限制）及 cgroup v1/v2 CPU 配额计算，取最严格限制；配额不足整数核时向上取整，至少运行一个任务。

该并行度统一用于所有依赖的 Meson/Ninja、CMake、Make 编译与安装（含 FFmpeg 和本机构建工具），并用于 Android NDK、Linux Clang、Windows llvm-mingw 的 LLD 线程数及 Full LTO 代码生成分区数。保留 Full LTO；其整体优化仍有串行阶段，因此不会始终占满全部核心。并行度仅参与最终 `mpv` 链接阶段缓存标识与构建元数据记录（前置静态库阶段不随核数变化而失效）。

未指定 `--ndk` 时，仅扫描 `$ANDROID_HOME/ndk/*` 的文件夹，将文件夹名按 `.` 拆分为数字版本排序，选择支持 API 28+ 的最高版本，并自动只读挂载到构建容器。本地没有合适 NDK 时，在容器内自动下载配置的工具链压缩包。

### 增量缓存

- 每个依赖按 DAG 上游身份哈希独立缓存在 `build/<target>/stages/<dep>/<dep_id>`，通过 `DESTDIR` 隔离安装，再干净拼装出 `prefix/`；只修改 `mpv` 或 `ffmpeg` 时，前置库直接复用缓存
- 拼装前缀时，所有文件统一使用 `shutil.copy2()` 独立拷贝，保留时间戳与权限。前缀内文件及供最终链接前重写的 `.pc` 元数据均与依赖缓存隔离
- 源码与工具链解包缓存默认使用原子解包后的元数据清单校验（毫秒级），`--verify-cache` 才做全量哈希校验

### `dist` 清理

每次实际构建开始前自动清理 `dist/`：删除旧提交产物和本次所选目标的上一份输出，并同步重写 `SHA256SUMS`。单目标构建会保留同一次 `mpv` 短哈希下其他目标的产物，以便多个目标并行构建；`--all` 持有全目标构建锁，只清理一次。

## 校验与打包

`build` 结束时自动执行打包，打包前强制运行二进制校验门禁。宿主上的独立 `package`、`verify` 同样自动进入构建容器，Linux 验证自动执行装载和初始化冒烟。两者也可单独调用。

```sh
# 校验运行库文件或交付 ZIP
python3 -m libmpv_build verify --target linux-x64 --path dist/libmpv-6a98198-r1-linux-x64.zip

# 对已构建的 prefix 重新打包
python3 -m libmpv_build package --target linux-x64 --prefix build/linux-x64/prefix
```

独立打包保留 `--output DIR` 与 `--strip TOOL`，支持仓库外的 prefix 和输出路径。仓库外的输入 prefix 只读挂载，打包临时文件写入容器临时目录。容器使用宿主 UID/GID，并将 `HOME` 设为可写的 `/tmp`。

`verify` 的检查项：

| 目标 | 检查 |
| --- | --- |
| 全部 | ELF/PE 架构正确；仅导出 `mpv_*` 公开符号，无第三方符号泄漏 |
| Android | `PT_LOAD` 16 KiB 对齐；导出 `av_jni_set_java_vm`；`DT_NEEDED` 仅限系统库白名单；禁止 API 30+ 标准 `DT_RELR`（保留 Android RELR） |
| Linux | 所需 `GLIBC` 符号版本 ≤ 2.43；`DT_NEEDED` 白名单；通过 `ctypes` 装载并初始化 |
| Windows | PE32+ AMD64 DLL；导入仅限系统 DLL 白名单；禁止转发导出和无名序号导出 |

`build-config.json` 可增加必须导出的公共 API，但不能删掉应用依赖的 stream callback、render callback、命令结果等最低运行契约。

`package` 的约束：

- 构建产物头文件完整性校验与 Linux 装载初始化冒烟强制执行，不提供跳过开关
- `build-info.json` 绑定编译输入身份、实际安装的库与头文件 SHA-256；输入身份或产物摘要不匹配时必须重新构建
- 打包期间输入发生变化即中止，并保留上一次成功的产物；ZIP 时间戳取自 `SOURCE_DATE_EPOCH`（默认 `0`）
- 独立 `package` 与同目标 `build` 共用同一把构建锁
- 构建或打包进程加载配置后若 `build-config.json` 变化，立即拒绝操作，需启动新进程重新加载配置

## 快照更新与发布说明

`update` 默认预览上游快照变化，`--write` 写入 `dependencies.json`。两个构建仓库使用相同的预览和写入方式。

```sh
python3 -m libmpv_build update                    # 解析上游最新跟踪分支快照
python3 -m libmpv_build update --write --commit   # 写入 dependencies.json 快照（含顶层 commit）并提交
python3 -m libmpv_build release-notes --output release-notes.md
```

- `update --write --commit` 解析所有跟踪 `master`/`main` 的上游依赖与动态子模块/`DEPS`，更新各依赖的 `commit`/`date` 以及顶层 `commit` 并提交（`mpv` 提交变化时重置 `revision` 为 `1`，仅其他依赖或工具链变化时自增 `revision`，也可通过 `--revision N` 或直接编辑 `dependencies.json` 手动调整）；若指定 `--mpv-commit`，不会更新 `dependencies.json`。
- `release-notes` 根据当前快照、`SHA256SUMS` 与基线快照生成 Markdown 发布说明。
- Wayland 维持固定版本 `1.26.0`（仅保留 `wayland-scanner` 与头文件）和 `wayland-protocols 1.50`，运行库直接链接 Ubuntu 26.04 系统 `libwayland-*`（1.24.0），原生支持 `wl_display_create_queue_with_name` 与 `wl_fixes_interface` 无需兼容补丁。

## CI

`.github/workflows/build.yml`：

| 触发 | 行为 |
| --- | --- |
| `pull_request` | 运行单元测试 |
| `schedule`（每日 UTC 20:30，北京时间次日 04:30） | 同步上游跟踪分支 `commit`/`date` 快照到 `dependencies.json` 并推送；随后构建四个目标，有更新且构建校验全部通过时发布 `<short_hash>-r<revision>` Release |
| `workflow_dispatch` | 通过 `mode` 选择操作、`publish` 选择发布策略；可选填写 `mpv_commit`（留空则跟踪最新 `master`）。填写 `mpv_commit` 时不更新 `dependencies.json` |

手动触发的 `mode` 下拉列表默认选择 `build only`。

| `mode` | 行为 |
| --- | --- |
| `build only` | 解析最新上游源码并构建四个目标，保留当前 `dependencies.json` 快照 |
| `update only` | 更新、提交并推送依赖快照后结束 |
| `update&build` | 更新、提交并推送依赖快照，再构建四个目标 |

`publish` 下拉列表默认选择 `never publish`，发布均要求四个目标构建和校验成功。`update only` 在快照更新后结束。

| `publish` | 行为 |
| --- | --- |
| `Always publish` | 构建成功后发布或更新 Release |
| `never publish` | 仅按 `mode` 执行更新或构建 |
| `only publish after updates` | 本次运行实际更新依赖快照且构建成功后发布或更新 Release |

所有模式都先运行单元测试。Release 以 `<short_hash>-r<revision>` 作为 tag，包含四平台 ZIP、`SHA256SUMS` 与发布说明。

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

脚本需要 Python 3.11 及以上版本（Ubuntu 26.04 CI 与构建镜像均满足）。

修改构建逻辑后运行：

```sh
python3 -m unittest discover -s tests -v
```

## 许可证

见 [LICENSE](LICENSE)，第三方组件许可证见 `licenses/`。
