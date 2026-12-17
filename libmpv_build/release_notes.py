"""Generate structured release notes comparing current dependency snapshots against a baseline."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from . import ROOT
from .config import TARGETS


def _dep_label(record: dict) -> str:
    commit = record.get("commit", "")
    version = record.get("version") or "-"
    if commit and not version.startswith("git-"):
        return f"{version} (`{commit[:8]}`)"
    if commit:
        return f"`{commit[:12]}`"
    return version


def _snapshot_notes(
    current: dict, baseline: dict | None, baseline_label: str | None
) -> list[str]:
    lines: list[str] = []
    if baseline is None:
        lines += ["### 依赖变更明细", "", "未找到可比较的基线快照。", ""]
    else:
        old_deps = baseline.get("dependencies", {})
        new_deps = current.get("dependencies", {})
        changes: list[tuple[str, str, str]] = []
        for name in sorted(set(old_deps) | set(new_deps)):
            if name not in old_deps:
                changes.append((name, "（新增）", _dep_label(new_deps[name])))
            elif name not in new_deps:
                changes.append((name, _dep_label(old_deps[name]), "（移除）"))
            else:
                ov = old_deps[name].get("version") or "-"
                nv = new_deps[name].get("version") or "-"
                oc = old_deps[name].get("commit", "")
                nc = new_deps[name].get("commit", "")
                if ov != nv or oc != nc:
                    changes.append(
                        (name, _dep_label(old_deps[name]), _dep_label(new_deps[name]))
                    )
        old_tc = baseline.get("toolchains", {})
        new_tc = current.get("toolchains", {})
        for tc in sorted(set(old_tc) | set(new_tc)):
            old = old_tc.get(tc, {})
            new = new_tc.get(tc, {})
            if old != new:
                changes.append(
                    (
                        f"toolchain:{tc}",
                        old.get("version") or old.get("image", "-"),
                        new.get("version") or new.get("image", "-"),
                    )
                )
        lines.append(
            f"### 依赖变更明细（对比 `{baseline_label}` 中记录的快照）"
            if baseline_label
            else "### 依赖变更明细"
        )
        lines.append("")
        if changes:
            lines += ["| 组件 | 旧版本 | 新版本 |", "| --- | --- | --- |"]
            for name, ov, nv in changes:
                lines.append(f"| {name} | {ov} | {nv} |")
        else:
            lines.append("本次依赖与工具链快照无变化。")
        lines.append("")
    lines += [
        "### 当前依赖快照",
        "",
        "| 组件 | 版本 | 提交 | 日期 |",
        "| --- | --- | --- | --- |",
    ]
    for name, record in current.get("dependencies", {}).items():
        version = record.get("version") or "-"
        dep_commit = record.get("commit", "")[:12] or "-"
        date = record.get("date") or "-"
        lines.append(f"| {name} | {version} | `{dep_commit}` | {date} |")
    return lines


def generate_release_notes(
    current: dict,
    sums_text: str,
    *,
    tag: str,
    commit: str,
    baseline: dict | None = None,
    baseline_label: str | None = None,
    mpv_commit: str | None = None,
    build_infos: list[dict] | None = None,
) -> str:
    effective_mpv_commit = mpv_commit or current["commit"]
    lines = [
        f"Release `{tag}` (mpv `{effective_mpv_commit}`, repo commit `{commit}`)",
        "",
    ]
    if build_infos:
        seen: set[str] = set()
        for info in build_infos:
            target = info.get("target")
            snapshot = info.get("sourceSnapshot")
            if target not in TARGETS or not isinstance(snapshot, dict):
                raise ValueError("Build metadata must contain a target and sourceSnapshot")
            if target in seen:
                raise ValueError(f"Duplicate build metadata for {target}")
            if info.get("artifactId") != tag or snapshot.get("commit") != effective_mpv_commit:
                raise ValueError(f"Build metadata for {target} does not match release {tag}")
            seen.add(target)
            target_baseline = baseline
            if baseline is not None:
                target_baseline = {
                    **baseline,
                    "dependencies": {
                        name: record
                        for name, record in baseline.get("dependencies", {}).items()
                        if target in record.get("targets", [target])
                    },
                    "toolchains": {
                        name: record
                        for name, record in baseline.get("toolchains", {}).items()
                        if name in snapshot.get("toolchains", {})
                    },
                }
            lines += [f"## {target}", ""]
            lines += _snapshot_notes(snapshot, target_baseline, baseline_label)
            lines.append("")
    else:
        effective = {**current, "dependencies": dict(current.get("dependencies", {}))}
        mpv = effective["dependencies"].get("mpv", {})
        if mpv_commit and mpv.get("commit") != mpv_commit:
            effective["dependencies"]["mpv"] = {
                **mpv,
                "commit": mpv_commit,
                "version": f"git-{mpv_commit[:12]}",
                "date": "-",
            }
        lines += _snapshot_notes(effective, baseline, baseline_label)
    lines += ["", "### SHA256SUMS", "", "```", sums_text.strip(), "```", ""]
    return "\n".join(lines)


def resolve_baseline_lock(
    baseline_ref: str | None = None, *, current_tag: str | None = None, root: Path = ROOT
) -> tuple[dict | None, str | None]:
    candidates: list[str] = []
    if baseline_ref:
        candidates.append(baseline_ref)
    else:
        try:
            gh_res = subprocess.run(
                [
                    "gh",
                    "release",
                    "list",
                    "--limit",
                    "20",
                    "--json",
                    "tagName,isPrerelease",
                ],
                cwd=root,
                capture_output=True,
                text=True,
                check=False,
            )
        except FileNotFoundError:
            pass
        else:
            if gh_res.returncode == 0 and gh_res.stdout.strip():
                try:
                    releases = json.loads(gh_res.stdout)
                except ValueError:
                    releases = []
                for item in releases if isinstance(releases, list) else ():
                    if not isinstance(item, dict) or item.get("isPrerelease"):
                        continue
                    tag = item.get("tagName")
                    if (
                        isinstance(tag, str)
                        and tag
                        and tag != current_tag
                    ):
                        candidates.append(tag)
                        break
        candidates.append("HEAD~1")

    for ref in candidates:
        res = subprocess.run(
            ["git", "-C", str(root), "show", f"{ref}:dependencies.json"],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode == 0:
            return json.loads(res.stdout), ref
    return None, None
