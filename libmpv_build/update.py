"""Resolve upstream tracking branches, dynamic children, and snapshot dependencies.json."""

from __future__ import annotations

import concurrent.futures
import json
import re
import subprocess
import tempfile
from pathlib import Path

from . import ROOT
from .config import BUILD_CONFIG, load_lock, validate_https_url
from .fs import atomic_write_text
from .locks import file_lock
from .process import run_retry
from .sources import fetch_commit, gitlinks, resolve_dependency, short_commit_hash


def resolve_one(
    item: tuple[str, dict],
    cache: Path,
    *,
    reference: str | None = None,
) -> tuple[str, dict]:
    name, specification = item
    validate_https_url(specification["repository"], f"Dependency {name}")
    ref = reference or (
        f"refs/heads/{specification['branch']}"
        if specification.get("branch")
        else specification.get("tag")
    )
    if not ref:
        raise ValueError(f"Git dependency {name} has no branch or tag")
    print(f"Resolving {name} ({ref})", flush=True)
    return name, resolve_dependency(name, specification, cache, reference=ref)


def resolve_children(lock_raw: dict, cache: Path) -> None:
    """Resolve build-required Git submodules and shaderc DEPS dynamically from their parents."""
    dependencies = lock_raw["dependencies"]
    needed_gitlinks = BUILD_CONFIG.update.required_gitlinks
    for parent, wanted in needed_gitlinks.items():
        if parent not in dependencies:
            continue
        for child, record in list(dependencies.items()):
            pin = record.get("pinFrom")
            if (
                child != parent
                and isinstance(pin, dict)
                and pin.get("type") == "gitlink"
                and pin.get("parent") == parent
            ):
                del dependencies[child]
        found: set[str] = set()
        for module in gitlinks(parent, dependencies[parent], cache):
            if module["path"] not in wanted:
                continue
            found.add(module["path"])
            name = f"{parent}_{Path(module['path']).name.lower()}".replace("-", "_")
            record = {
                "repository": module["repository"],
                "version": f"git-{module['commit'][:12]}",
                "targets": dependencies[parent]["targets"],
                "pinFrom": {
                    "type": "gitlink",
                    "parent": parent,
                    "path": module["path"],
                },
            }
            existing = dependencies.get(name)
            if existing is not None and existing.get("pinFrom") != record["pinFrom"]:
                raise ValueError(f"Pinned dependency name collision: {name}")
            print(f"Resolving {name} {module['commit'][:12]}", flush=True)
            dependencies[name] = resolve_dependency(
                name, record, cache, module["commit"]
            )
        if found != wanted:
            raise ValueError(
                f"{parent} is missing required submodules: {sorted(wanted - found)}"
            )

    if "shaderc" in dependencies:
        for child, record in list(dependencies.items()):
            pin = record.get("pinFrom")
            if (
                isinstance(pin, dict)
                and pin.get("type") == "deps"
                and pin.get("parent") == "shaderc"
            ):
                del dependencies[child]
        directory, commit, _ = fetch_commit(
            "shaderc", dependencies["shaderc"], cache, dependencies["shaderc"]["commit"]
        )
        contents = run_retry(["git", "-C", str(directory), "show", f"{commit}:DEPS"])
        for name, variable, repository in BUILD_CONFIG.update.shaderc_deps:
            match = re.search(
                rf"['\"]{variable}['\"]\s*:\s*['\"]([0-9a-f]{{40}})['\"]", contents
            )
            if not match:
                raise ValueError(f"Missing {variable} in shaderc DEPS")
            child = match.group(1)
            record = {
                "repository": repository,
                "version": f"git-{child[:12]}",
                "targets": ["windows-x64"],
                "pinFrom": {"type": "deps", "parent": "shaderc", "variable": variable},
            }
            print(f"Resolving {name} {child[:12]}", flush=True)
            dependencies[name] = resolve_dependency(name, record, cache, child)


def _validate_candidate(candidate: dict, root: Path) -> None:
    """Validate snapshot schema before writing dependencies.json."""
    with tempfile.TemporaryDirectory(prefix=".validate-lock-", dir=root) as transaction:
        candidate_path = Path(transaction) / "dependencies.json"
        candidate_path.write_text(json.dumps(candidate, indent=4), encoding="utf-8")
        load_lock(candidate_path)


def resolve_upstream_snapshot(
    lock_raw: dict,
    cache: Path,
    *,
    mpv_commit: str | None = None,
) -> dict:
    """Resolve tracking upstream branches (or an explicit mpv_commit) and dynamic children."""
    candidate = json.loads(json.dumps(lock_raw))
    roots = [
        (name, specification)
        for name, specification in candidate["dependencies"].items()
        if "pinFrom" not in specification
        and "repository" in specification
        and (
            "branch" in specification
            or (name == "mpv" and mpv_commit is not None)
        )
    ]
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        futures = [
            pool.submit(
                resolve_one,
                item,
                cache,
                reference=mpv_commit if item[0] == "mpv" and mpv_commit else None,
            )
            for item in roots
        ]
        for future in concurrent.futures.as_completed(futures):
            name, specification = future.result()
            candidate["dependencies"][name] = specification
    resolve_children(candidate, cache)
    candidate["commit"] = candidate["dependencies"]["mpv"]["commit"]
    return candidate


def _write_update(
    original_text: str,
    candidate: dict,
    lock_path: Path,
) -> None:
    if lock_path.read_text(encoding="utf-8") != original_text:
        raise ValueError(
            "dependencies.json changed during update; retry without overwriting concurrent edits"
        )
    atomic_write_text(
        lock_path, json.dumps(candidate, indent=4, ensure_ascii=False) + "\n"
    )


def _snapshot_without_revision(lock_raw: dict) -> dict:
    return {k: v for k, v in lock_raw.items() if k != "revision"}


def _validate_revision(revision: int) -> int:
    if type(revision) is not int or revision < 1:
        raise ValueError("Revision must be a positive integer")
    return revision


def run_update(
    *,
    lock_path: Path,
    cache_root: Path,
    write: bool = False,
    commit: bool = False,
    mpv_commit: str | None = None,
    revision: int | None = None,
    github_output: Path | None = None,
    root: Path = ROOT,
) -> dict:
    root = root.resolve()
    if commit:
        lock_path.resolve().relative_to(root)
    if revision is not None:
        _validate_revision(revision)
    with file_lock(root / ".cache/locks/update.lock"):
        original_text = lock_path.read_text(encoding="utf-8")
        original = json.loads(original_text)
        _validate_candidate(original, root)
        original_revision = original["revision"]
        if mpv_commit is not None:
            candidate = resolve_upstream_snapshot(
                original, cache_root, mpv_commit=mpv_commit
            )
            if revision is not None:
                candidate["revision"] = revision
            elif candidate["commit"] == original["commit"]:
                candidate["revision"] = original_revision
            else:
                candidate["revision"] = 1
            changed = False
        else:
            candidate = resolve_upstream_snapshot(original, cache_root)
            if revision is not None:
                candidate["revision"] = revision
            elif candidate["commit"] != original["commit"]:
                candidate["revision"] = 1
            elif _snapshot_without_revision(candidate) != _snapshot_without_revision(
                original
            ):
                candidate["revision"] = original_revision + 1
            else:
                candidate["revision"] = original_revision
            _validate_candidate(candidate, root)
            changed = original != candidate
            if changed and (write or commit):
                _write_update(original_text, candidate, lock_path)
                if commit:
                    rel_lock = str(lock_path.resolve().relative_to(root))
                    subprocess.run(
                        ["git", "-C", str(root), "add", "--", rel_lock], check=True
                    )
                    subprocess.run(
                        [
                            "git",
                            "-C",
                            str(root),
                            "commit",
                            "--only",
                            "-m",
                            "Update upstream dependency snapshot",
                            "--",
                            rel_lock,
                        ],
                        check=True,
                    )
    mpv_sha = candidate["commit"]
    short_hash = short_commit_hash(
        "mpv", candidate["dependencies"]["mpv"], cache_root, mpv_sha
    )
    resolved_revision = candidate["revision"]
    release_tag = f"{short_hash}-r{resolved_revision}"
    result = {
        "changed": changed,
        "dependencies": len(candidate["dependencies"]),
        "commit": mpv_sha,
        "shortCommit": short_hash,
        "revision": resolved_revision,
        "releaseTag": release_tag,
    }
    if github_output is not None:
        head_commit = subprocess.check_output(
            ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
        ).strip()
        with github_output.open("a", encoding="utf-8") as stream:
            stream.write(
                f"changed={str(changed).lower()}\n"
                f"commit={head_commit}\n"
                f"mpv_commit={mpv_sha}\n"
                f"short_hash={short_hash}\n"
                f"revision={resolved_revision}\n"
                f"release_tag={release_tag}\n"
            )
    return result
