"""Toolchain resolution, verified caching, and compiler/environment setup."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import tempfile
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from . import ROOT
from .config import (
    BUILD_CONFIG,
    LockFile,
    TargetProfile,
    validate_https_url,
)
from .fs import (
    archive_hash_tree,
    atomic_replace_dir,
    capture_tree_manifest,
    extract_archive_safe,
    verify_tree_manifest,
)
from .locks import cache_lock
from .process import capture_cmd, require_build_container, require_executable

TOOLCHAIN_MARKER = ".complete.json"


@dataclass(frozen=True)
class ToolchainContext:
    profile: TargetProfile
    toolroot: Path | None
    prefix: Path
    cc: str
    cxx: str
    ar: str
    ranlib: str
    nm: str
    strip: str
    objcopy: str
    windres: str | None
    compiler_version: str
    cflags: list[str]
    cxxflags: list[str]
    ldflags: list[str]
    env: dict[str, str]
    jobs: int

    def cflags_for(
        self, opt: str = "Oz", *, hidden_visibility: bool = True, lto: bool = True
    ) -> list[str]:
        flags = [
            flag
            for flag in self.cflags
            if not flag.startswith("-O")
            and (hidden_visibility or flag != "-fvisibility=hidden")
            and (lto or not flag.startswith("-flto"))
        ]
        return [f"-{opt}", *flags]

    def cxxflags_for(
        self, opt: str = "Oz", *, hidden_visibility: bool = True, lto: bool = True
    ) -> list[str]:
        flags = [
            flag
            for flag in self.cxxflags
            if not flag.startswith("-O")
            and (
                hidden_visibility
                or flag not in ("-fvisibility=hidden", "-fvisibility-inlines-hidden")
            )
            and (lto or not flag.startswith("-flto"))
        ]
        return [f"-{opt}", *flags]

    def ldflags_for(self, *, lto: bool = True) -> list[str]:
        if lto:
            return list(self.ldflags)
        return [
            flag
            for flag in self.ldflags
            if not flag.startswith("-flto")
            and not flag.startswith("-Wl,--lto-")
            and "lldlto" not in flag
        ]

    def env_for(
        self, opt: str = "Oz", *, hidden_visibility: bool = True, lto: bool = True
    ) -> dict[str, str]:
        env = self.env.copy()
        env["CFLAGS"] = shlex.join(
            self.cflags_for(opt, hidden_visibility=hidden_visibility, lto=lto)
        )
        env["CXXFLAGS"] = shlex.join(
            self.cxxflags_for(opt, hidden_visibility=hidden_visibility, lto=lto)
        )
        if not lto:
            env["LDFLAGS"] = shlex.join(
                self.ldflags_for(lto=False) + [f"-L{self.prefix}/lib"]
            )
        return env


def restore_toolchain_archive(
    record: dict, cache_root: Path, *, verify_cache: bool = False
) -> Path:
    """Download and atomically extract a toolchain archive keyed by its URL."""
    url = record["url"]
    validate_https_url(url, "Toolchain URL")
    cache_key = hashlib.sha256(url.encode("utf-8")).hexdigest()
    with cache_lock(cache_root, "toolchain", cache_key):
        return _restore_toolchain_unlocked(
            url, cache_key, cache_root, verify_cache=verify_cache
        )


def _restore_toolchain_unlocked(
    url: str,
    cache_key: str,
    cache_root: Path,
    *,
    verify_cache: bool,
) -> Path:
    destination = cache_root / "toolchains" / cache_key
    marker = destination / TOOLCHAIN_MARKER
    destination.parent.mkdir(parents=True, exist_ok=True)
    archive = destination.parent / (
        cache_key + (".zip" if url.endswith(".zip") else ".tar.xz")
    )

    if not verify_cache and marker.is_file() and not marker.is_symlink():
        try:
            recorded = json.loads(marker.read_text(encoding="utf-8"))
            if (
                isinstance(recorded, dict)
                and recorded.get("schemaVersion") == 2
                and recorded.get("cacheKey") == cache_key
                and isinstance(recorded.get("manifest"), dict)
                and verify_tree_manifest(
                    destination, recorded["manifest"], exclude=(TOOLCHAIN_MARKER,)
                )
            ):
                return destination
        except (OSError, ValueError):
            pass

    if not archive.is_file() or archive.is_symlink():
        with tempfile.NamedTemporaryFile(
            dir=archive.parent, prefix=f".{cache_key}-", delete=False
        ) as target:
            temporary = Path(target.name)
            try:
                with urllib.request.urlopen(url, timeout=120) as response:
                    shutil.copyfileobj(response, target)
                target.flush()
                temporary.replace(archive)
            finally:
                temporary.unlink(missing_ok=True)

    if verify_cache and marker.is_file() and not marker.is_symlink():
        try:
            recorded = json.loads(marker.read_text(encoding="utf-8"))
            if (
                isinstance(recorded, dict)
                and recorded.get("schemaVersion") == 2
                and recorded.get("cacheKey") == cache_key
                and isinstance(recorded.get("manifest"), dict)
            ):
                strict = archive_hash_tree(archive)
                if verify_tree_manifest(
                    destination,
                    recorded["manifest"],
                    exclude=(TOOLCHAIN_MARKER,),
                    strict_hashes=strict,
                ):
                    return destination
        except (OSError, ValueError):
            pass

    staging = Path(tempfile.mkdtemp(prefix=f".{cache_key}-", dir=destination.parent))
    try:
        extract_archive_safe(archive, staging)
        manifest = capture_tree_manifest(staging, exclude=(TOOLCHAIN_MARKER,))
        if verify_cache:
            strict = archive_hash_tree(archive)
            if not verify_tree_manifest(
                staging, manifest, exclude=(TOOLCHAIN_MARKER,), strict_hashes=strict
            ):
                raise RuntimeError(
                    "Extracted toolchain differs from its cached archive"
                )
        payload = {"schemaVersion": 2, "cacheKey": cache_key, "manifest": manifest}
        (staging / TOOLCHAIN_MARKER).write_text(
            json.dumps(payload, indent=4, sort_keys=True) + "\n", encoding="utf-8"
        )
        atomic_replace_dir(staging, destination)
    finally:
        if staging.exists():
            shutil.rmtree(staging)
    return destination


def find_toolchain_root(root: Path, marker: str) -> Path:
    if (root / marker).is_file():
        return root
    choices = [
        item for item in root.iterdir() if item.is_dir() and (item / marker).is_file()
    ]
    if len(choices) != 1:
        raise RuntimeError(f"Expected one toolchain containing {marker} under {root}")
    return choices[0]


def _android_ndk_revision(root: Path) -> str | None:
    try:
        properties = (root / "source.properties").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    actual = re.search(r"^Pkg\.Revision\s*=\s*(\S+)\s*$", properties, re.MULTILINE)
    return actual.group(1) if actual else None


def _android_ndk_revision_tuple(revision: str | None) -> tuple[int, ...] | None:
    if not revision or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", revision):
        return None
    parts = tuple(int(part) for part in revision.split("."))
    if parts[0] < 21:
        return None
    return parts


def find_local_android_ndk(ndk_arg: str | None = None) -> Path | None:
    """Use an explicit NDK or select the highest numeric directory under ANDROID_HOME."""
    if ndk_arg:
        explicit = Path(ndk_arg).expanduser()
        if not (explicit / "source.properties").is_file() or (
            _android_ndk_revision_tuple(_android_ndk_revision(explicit)) is None
        ):
            raise RuntimeError(
                f"The requested Android NDK directory is invalid or too old for API 28+: {ndk_arg}"
            )
        return explicit.resolve()

    sdk = os.environ.get("ANDROID_HOME")
    if not sdk:
        return None
    ndk_parent = Path(sdk).expanduser() / "ndk"
    if not ndk_parent.is_dir():
        return None
    latest: Path | None = None
    latest_revision: tuple[int, ...] = ()
    for candidate in ndk_parent.iterdir():
        if not candidate.is_dir():
            continue
        revision = _android_ndk_revision_tuple(candidate.name)
        if revision is not None and revision > latest_revision:
            latest = candidate
            latest_revision = revision
    return latest.resolve() if latest is not None else None


def resolve_android_ndk(
    lock: LockFile,
    ndk_arg: str | None,
    cache_root: Path,
    *,
    verify_cache: bool = False,
) -> Path:
    """Resolve Android NDK via explicit flag, ANDROID_HOME, or archive download."""
    root = find_local_android_ndk(ndk_arg)
    if root is not None:
        return root
    record = lock.toolchains["android"].raw
    root = find_toolchain_root(
        restore_toolchain_archive(record, cache_root, verify_cache=verify_cache),
        "source.properties",
    )
    if _android_ndk_revision_tuple(_android_ndk_revision(root)) is None:
        raise RuntimeError(f"Downloaded Android NDK is invalid or too old for API 28+: {root}")
    return root


def _strip_host_compiler_env(env: dict[str, str]) -> None:
    for key in (
        "CC",
        "CXX",
        "CFLAGS",
        "CXXFLAGS",
        "CPPFLAGS",
        "LDFLAGS",
        "CPATH",
        "LIBRARY_PATH",
        "C_INCLUDE_PATH",
        "CPLUS_INCLUDE_PATH",
        "PKG_CONFIG_PATH",
        "PKG_CONFIG_SYSROOT_DIR",
    ):
        env.pop(key, None)


def _max_source_date_epoch(lock: LockFile) -> str | None:
    dates = [spec.date for spec in lock.dependencies.values() if spec.date]
    if not dates:
        return None
    instants = []
    for value in dates:
        source_date = datetime.fromisoformat(value)
        if source_date.tzinfo is None:
            source_date = source_date.replace(tzinfo=UTC)
        instants.append(source_date.timestamp())
    return str(int(max(instants)))


def linker_parallel_flags(system: str, jobs: int) -> list[str]:
    """Expand the configured linker thread and Full LTO partition budgets."""
    if jobs < 1:
        raise ValueError("Build jobs must be positive")
    tc_cfg = BUILD_CONFIG.toolchain
    return [
        flag.replace("{jobs}", str(jobs))
        for flag in (*tc_cfg.common_ldflags, *tc_cfg.systems[system].ldflags)
        if "{jobs}" in flag
    ]


def prepare_toolchain(
    lock: LockFile,
    profile: TargetProfile,
    prefix: Path,
    *,
    jobs: int,
    ndk: str | None = None,
    toolchain: str | None = None,
    cache_root: Path | None = None,
    verify_cache: bool = False,
) -> ToolchainContext:
    if jobs < 1:
        raise ValueError("Build jobs must be positive")
    require_build_container()
    cache = cache_root or (ROOT / ".cache")
    env = os.environ.copy()
    _strip_host_compiler_env(env)
    toolroot: Path | None = None
    windres: str | None = None

    if profile.system == "android":
        toolroot = resolve_android_ndk(lock, ndk, cache, verify_cache=verify_cache)
        binaries = toolroot / "toolchains/llvm/prebuilt/linux-x86_64/bin"
        cc = binaries / f"{profile.triple}{profile.api}-clang"
        cxx = binaries / f"{profile.triple}{profile.api}-clang++"
    elif profile.system == "windows":
        record = lock.toolchains["windows"].raw
        if toolchain:
            toolroot = Path(toolchain).expanduser().resolve()
        else:
            toolroot = find_toolchain_root(
                restore_toolchain_archive(record, cache, verify_cache=verify_cache),
                "bin/x86_64-w64-mingw32-clang",
            )
        binaries = toolroot / "bin"
        cc = binaries / "x86_64-w64-mingw32-clang"
        cxx = binaries / "x86_64-w64-mingw32-clang++"
        windres_path = binaries / "x86_64-w64-mingw32-windres"
        windres = str(windres_path)
    else:
        release_info = Path("/etc/os-release").read_text(encoding="utf-8")
        ldd_line = capture_cmd(["ldd", "--version"]).splitlines()[0]
        if (
            'VERSION_ID="26.04"' not in release_info
            or "2.43" not in ldd_line
        ):
            raise RuntimeError(
                "Linux builds require the Ubuntu 26.04 build container (glibc 2.43)"
            )
        cc = Path(require_executable("clang"))
        cxx = Path(require_executable("clang++"))
        binaries = cc.parent

    for tool in (cc, cxx):
        if not tool.is_file():
            raise RuntimeError(f"Compiler is missing: {tool}")

    env["PATH"] = (
        str(prefix / "bin")
        + os.pathsep
        + str(binaries)
        + os.pathsep
        + env.get("PATH", "")
    )
    if profile.system == "linux":
        ar = require_executable("llvm-ar")
        ranlib = require_executable("llvm-ranlib")
        nm = require_executable("llvm-nm")
        strip = require_executable("llvm-strip")
        objcopy = require_executable("llvm-objcopy")
    else:
        tools: dict[str, str] = {}
        for attr, name in (
            ("ar", "llvm-ar"),
            ("ranlib", "llvm-ranlib"),
            ("nm", "llvm-nm"),
            ("strip", "llvm-strip"),
            ("objcopy", "llvm-objcopy"),
        ):
            candidate = binaries / name
            if profile.system == "windows" and not candidate.is_file():
                candidate = (
                    binaries / f"x86_64-w64-mingw32-{name.removeprefix('llvm-')}"
                )
            tools[attr] = str(candidate)
        ar = tools["ar"]
        ranlib = tools["ranlib"]
        nm = tools["nm"]
        strip = tools["strip"]
        objcopy = tools["objcopy"]

    tc_cfg = BUILD_CONFIG.toolchain
    march_flag = f"-march={tc_cfg.march[profile.cpu]}"
    sys_cfg = tc_cfg.systems[profile.system]
    cflags = [
        f"-{tc_cfg.default_opt}",
        march_flag,
        *tc_cfg.common_cflags,
        f"-flto={tc_cfg.lto}",
        f"-ffile-prefix-map={ROOT}=.",
        f"-I{prefix}/include",
        *sys_cfg.cflags,
        *sys_cfg.arch_cflags.get(profile.cpu, ()),
    ]
    ldflags = [
        "-fuse-ld=lld",
        f"-flto={tc_cfg.lto}",
        *(
            flag.replace("{jobs}", str(jobs))
            for flag in (*tc_cfg.common_ldflags, *sys_cfg.ldflags)
        ),
    ]
    cxxflags = [*cflags, *sys_cfg.cxxflags]

    env.update(
        CC=str(cc),
        CXX=str(cxx),
        AR=ar,
        RANLIB=ranlib,
        NM=nm,
        STRIP=strip,
        CFLAGS=shlex.join(cflags),
        CXXFLAGS=shlex.join(cxxflags),
        CPPFLAGS=f"-I{prefix}/include",
        LDFLAGS=shlex.join(ldflags + [f"-L{prefix}/lib"]),
        CMAKE_PREFIX_PATH=str(prefix),
    )

    pc_paths = [str(prefix / "lib/pkgconfig"), str(prefix / "share/pkgconfig")]
    if profile.system == "linux":
        pc_paths += ["/usr/lib/x86_64-linux-gnu/pkgconfig", "/usr/share/pkgconfig"]
    env["PKG_CONFIG_LIBDIR"] = os.pathsep.join(pc_paths)

    epoch = _max_source_date_epoch(lock)
    if epoch is not None:
        env["SOURCE_DATE_EPOCH"] = epoch

    compiler_version = capture_cmd([str(cc), "--version"])
    return ToolchainContext(
        profile=profile,
        toolroot=toolroot,
        prefix=prefix,
        cc=str(cc),
        cxx=str(cxx),
        ar=ar,
        ranlib=ranlib,
        nm=nm,
        strip=strip,
        objcopy=objcopy,
        windres=windres,
        compiler_version=compiler_version,
        cflags=cflags,
        cxxflags=cxxflags,
        ldflags=ldflags,
        env=env,
        jobs=jobs,
    )
