"""Generate structured release notes comparing current dependency snapshots against a baseline."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from . import ROOT


def _dep_label(record: dict) -> str:
    commit = record.get("commit", "")
    version = record.get("version") or "-"
    if commit and not version.startswith("git-"):
        return f"{version} (`{commit[:8]}`)"
    if commit:
        return f"`{commit[:12]}`"
    return version


def generate_release_notes(
    current: dict,
    sums_text: str,
    *,
    tag: str,
    commit: str,
    baseline: dict | None = None,
    baseline_label: str | None = None,
    mpv_commit: str | None = None,
) -> str:
    effective_mpv_commit = mpv_commit or current["commit"]
    mpv_short = effective_mpv_commit[:12]
    lines = [
        f"Release `{tag}` (mpv `{mpv_short}`, repo commit `{commit}`)",
        "",
    ]
    if baseline is not None:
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
            ov = old_tc.get(tc, {}).get("version", "-")
            nv = new_tc.get(tc, {}).get("version", "-")
            if ov != nv:
                changes.append((f"toolchain:{tc}", ov, nv))
        lines.append(
            f"### 依赖变更明细（对比 `{baseline_label}`）"
            if baseline_label
            else "### 依赖变更明细"
        )
        lines.append("")
        if changes:
            lines += ["| 组件 | 旧版本 | 新版本 |", "| --- | --- | --- |"]
            for name, ov, nv in changes:
                lines.append(f"| {name} | {ov} | {nv} |")
        else:
            lines.append("本次依赖与工具链快照无变化（构建规则或配置更新）。")
        lines.append("")

    lines += [
        "### 当前依赖快照",
        "",
        "| 组件 | 版本 | 提交 | 日期 |",
        "| --- | --- | --- | --- |",
    ]
    for name, rec in current.get("dependencies", {}).items():
        if "pinFrom" in rec:
            continue
        if name == "mpv" and mpv_commit and rec.get("commit") != mpv_commit:
            version = f"git-{mpv_commit[:12]}"
            dep_commit = mpv_commit[:12]
        else:
            version = rec.get("version") or "-"
            dep_commit = rec.get("commit", "")[:12] or "-"
        date = rec.get("date") or "-"
        lines.append(f"| {name} | {version} | `{dep_commit}` | {date} |")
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
