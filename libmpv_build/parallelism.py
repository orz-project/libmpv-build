"""Detect the CPU capacity available to native and container builds."""

from __future__ import annotations

import os
import re
from pathlib import Path, PurePosixPath


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def _unescape_mount_path(value: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), value)


def _quota_count(directory: Path, *, unified: bool) -> int | None:
    if unified:
        values = _read_text(directory / "cpu.max").split()
    else:
        values = [
            _read_text(directory / "cpu.cfs_quota_us").strip(),
            _read_text(directory / "cpu.cfs_period_us").strip(),
        ]
    if len(values) != 2:
        return None
    try:
        quota, period = map(int, values)
    except ValueError:
        return None
    if quota <= 0 or period <= 0:
        return None
    return (quota + period - 1) // period


def _cgroup_cpu_limits() -> list[int]:
    memberships: list[tuple[bool, PurePosixPath]] = []
    for line in _read_text(Path("/proc/self/cgroup")).splitlines():
        fields = line.split(":", 2)
        if len(fields) == 3 and (not fields[1] or "cpu" in fields[1].split(",")):
            memberships.append((not fields[1], PurePosixPath(fields[2])))

    limits: list[int] = []
    for line in _read_text(Path("/proc/self/mountinfo")).splitlines():
        left, separator, right = line.partition(" - ")
        fields, mount = left.split(), right.split()
        if not separator or len(fields) < 5 or len(mount) < 3:
            continue
        unified = mount[0] == "cgroup2"
        if not unified and not (
            mount[0] == "cgroup" and "cpu" in mount[2].split(",")
        ):
            continue
        root = PurePosixPath(_unescape_mount_path(fields[3]))
        mountpoint = Path(_unescape_mount_path(fields[4]))
        for membership_unified, membership in memberships:
            if membership_unified != unified:
                continue
            try:
                relative = membership.relative_to(root)
            except ValueError:
                # A cgroup namespace reports its own root as "/".
                if membership != PurePosixPath("/"):
                    continue
                relative = PurePosixPath(".")
            if ".." in relative.parts:
                continue
            directory = mountpoint / relative
            while True:
                quota = _quota_count(directory, unified=unified)
                if quota is not None:
                    limits.append(quota)
                if directory == mountpoint:
                    break
                directory = directory.parent
    return limits


def available_cpu_count() -> int:
    """Return logical CPU capacity, respecting affinity and cgroup quotas.

    Fractional CPU quotas round up so a remaining CPU share can be used.
    Ancestor quotas also apply to the current cgroup.
    """
    try:
        count = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        count = os.cpu_count() or 1
    return max(1, min([count, *_cgroup_cpu_limits()]))
