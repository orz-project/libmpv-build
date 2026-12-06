from __future__ import annotations

import copy
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from libmpv_build import ROOT
from libmpv_build.config import load_lock
from libmpv_build.release_notes import generate_release_notes, resolve_baseline_lock
from libmpv_build.update import (
    resolve_children,
    resolve_one,
    resolve_upstream_snapshot,
    run_update,
)


class UpdateAndReleaseNotesTests(unittest.TestCase):
    def test_resolve_upstream_snapshot_updates_tracking_deps_and_top_level_commit(
        self,
    ) -> None:
        raw = load_lock(ROOT / "dependencies.json").raw
        new_mpv = "a" * 40
        new_ffmpeg = "b" * 40

        def fake_resolve(item, _cache, *, reference=None):
            name, spec = item
            if name == "mpv":
                commit = reference if reference and len(reference) == 40 else new_mpv
                return name, {
                    **spec,
                    "commit": commit,
                    "version": f"git-{commit[:12]}",
                    "date": "2026-12-02T00:00:00Z",
                }
            if name == "ffmpeg":
                return name, {
                    **spec,
                    "commit": new_ffmpeg,
                    "version": f"git-{new_ffmpeg[:12]}",
                    "date": "2026-12-02T00:00:00Z",
                }
            return name, spec

        with (
            mock.patch("libmpv_build.update.resolve_one", side_effect=fake_resolve) as res_mock,
            mock.patch("libmpv_build.update.resolve_children"),
        ):
            updated = resolve_upstream_snapshot(raw, Path("unused"))
        called_names = {call.args[0][0] for call in res_mock.call_args_list}
        self.assertIn("mpv", called_names)
        self.assertIn("ffmpeg", called_names)
        self.assertNotIn("zlib-ng", called_names)
        self.assertNotIn("wayland", called_names)
        self.assertNotIn("libiconv", called_names)
        self.assertEqual(updated["commit"], new_mpv)
        self.assertEqual(updated["dependencies"]["mpv"]["commit"], new_mpv)
        self.assertEqual(updated["dependencies"]["ffmpeg"]["commit"], new_ffmpeg)

    def test_run_update_does_not_modify_dependencies_json_when_mpv_commit_given(
        self,
    ) -> None:
        original = load_lock(ROOT / "dependencies.json").raw
        original_text = json.dumps(original, indent=4) + "\n"
        pinned = "c" * 40
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lock_path = root / "dependencies.json"
            lock_path.write_text(original_text, encoding="utf-8")
            gh_out = root / "github-output"
            with (
                mock.patch(
                    "libmpv_build.update.resolve_upstream_snapshot",
                    return_value={
                        **original,
                        "commit": pinned,
                        "dependencies": {
                            **original["dependencies"],
                            "mpv": {
                                **original["dependencies"]["mpv"],
                                "commit": pinned,
                            },
                        },
                    },
                ) as snapshot_mock,
                mock.patch(
                    "libmpv_build.update.short_commit_hash",
                    return_value="ccccccc",
                ),
                mock.patch(
                    "libmpv_build.update.subprocess.check_output",
                    return_value="1" * 40 + "\n",
                ),
            ):
                result = run_update(
                    lock_path=lock_path,
                    cache_root=root / "cache",
                    write=True,
                    commit=False,
                    mpv_commit=pinned,
                    github_output=gh_out,
                    root=root,
                )
            snapshot_mock.assert_called_once_with(
                original, root / "cache", mpv_commit=pinned
            )
            self.assertFalse(result["changed"])
            self.assertEqual(result["commit"], pinned)
            self.assertEqual(result["revision"], 1)
            self.assertEqual(result["releaseTag"], "ccccccc-r1")
            self.assertEqual(lock_path.read_text(encoding="utf-8"), original_text)
            output_text = gh_out.read_text(encoding="utf-8")
            self.assertIn("changed=false", output_text)
            self.assertIn(f"mpv_commit={pinned}", output_text)
            self.assertIn("revision=1", output_text)
            self.assertIn("release_tag=ccccccc-r1", output_text)

    def test_run_update_commits_updated_dependencies_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            def git(*args: str) -> str:
                return subprocess.check_output(
                    ["git", "-C", str(root), *args], text=True
                ).strip()

            git("init", "--quiet")
            git("config", "user.name", "Update test")
            git("config", "user.email", "test@example.invalid")
            lock_path = root / "dependencies.json"
            original = load_lock().raw
            lock_path.write_text(json.dumps(original), encoding="utf-8")
            unrelated = root / "unrelated.txt"
            unrelated.write_bytes(b"previous")
            git("add", "dependencies.json", "unrelated.txt")
            git("commit", "--quiet", "-m", "Initial fixture")
            unrelated.write_bytes(b"staged user work")
            git("add", "unrelated.txt")

            candidate = copy.deepcopy(original)
            new_mpv = "0" * 40
            candidate["commit"] = new_mpv
            candidate["dependencies"]["mpv"]["commit"] = new_mpv
            with (
                mock.patch(
                    "libmpv_build.update.resolve_upstream_snapshot", return_value=candidate
                ),
                mock.patch(
                    "libmpv_build.update.short_commit_hash",
                    return_value="0000000",
                ),
            ):
                result = run_update(
                    lock_path=lock_path,
                    cache_root=root / "cache",
                    root=root,
                    commit=True,
                )
            committed = git(
                "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"
            ).splitlines()
            self.assertEqual(committed, ["dependencies.json"])
            self.assertEqual(git("diff", "--cached", "--name-only"), "unrelated.txt")
            self.assertTrue(result["changed"])
            self.assertEqual(result["revision"], 1)
            self.assertEqual(result["releaseTag"], "0000000-r1")
            self.assertEqual(json.loads(lock_path.read_text())["commit"], new_mpv)

    def test_run_update_revision_auto_increments_resets_and_supports_override(
        self,
    ) -> None:
        original = copy.deepcopy(load_lock().raw)
        original["revision"] = 2
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lock_path = root / "dependencies.json"
            lock_path.write_text(json.dumps(original), encoding="utf-8")

            # 1) No change keeps revision=2
            with (
                mock.patch(
                    "libmpv_build.update.resolve_upstream_snapshot",
                    return_value=copy.deepcopy(original),
                ),
                mock.patch(
                    "libmpv_build.update.short_commit_hash",
                    return_value="6a98198",
                ),
            ):
                unchanged = run_update(
                    lock_path=lock_path,
                    cache_root=root / "cache",
                    write=True,
                    root=root,
                )
            self.assertFalse(unchanged["changed"])
            self.assertEqual(unchanged["revision"], 2)
            self.assertEqual(unchanged["releaseTag"], "6a98198-r2")

            # 2) Non-mpv dependency change increments revision 2 -> 3
            dep_changed = copy.deepcopy(original)
            dep_changed["dependencies"]["ffmpeg"]["commit"] = "f" * 40
            with (
                mock.patch(
                    "libmpv_build.update.resolve_upstream_snapshot",
                    return_value=dep_changed,
                ),
                mock.patch(
                    "libmpv_build.update.short_commit_hash",
                    return_value="6a98198",
                ),
            ):
                bumped = run_update(
                    lock_path=lock_path,
                    cache_root=root / "cache",
                    write=True,
                    root=root,
                )
            self.assertTrue(bumped["changed"])
            self.assertEqual(bumped["revision"], 3)
            self.assertEqual(bumped["releaseTag"], "6a98198-r3")
            self.assertEqual(json.loads(lock_path.read_text())["revision"], 3)

            # 3) Manual revision override takes precedence
            with (
                mock.patch(
                    "libmpv_build.update.resolve_upstream_snapshot",
                    return_value=copy.deepcopy(json.loads(lock_path.read_text())),
                ),
                mock.patch(
                    "libmpv_build.update.short_commit_hash",
                    return_value="6a98198",
                ),
            ):
                manual = run_update(
                    lock_path=lock_path,
                    cache_root=root / "cache",
                    write=True,
                    revision=7,
                    root=root,
                )
            self.assertTrue(manual["changed"])
            self.assertEqual(manual["revision"], 7)
            self.assertEqual(manual["releaseTag"], "6a98198-r7")

            # 4) mpv commit change resets revision to 1
            mpv_changed = copy.deepcopy(json.loads(lock_path.read_text()))
            mpv_changed["commit"] = "9" * 40
            mpv_changed["dependencies"]["mpv"]["commit"] = "9" * 40
            with (
                mock.patch(
                    "libmpv_build.update.resolve_upstream_snapshot",
                    return_value=mpv_changed,
                ),
                mock.patch(
                    "libmpv_build.update.short_commit_hash",
                    return_value="9999999",
                ),
            ):
                reset = run_update(
                    lock_path=lock_path,
                    cache_root=root / "cache",
                    write=True,
                    root=root,
                )
            self.assertTrue(reset["changed"])
            self.assertEqual(reset["revision"], 1)
            self.assertEqual(reset["releaseTag"], "9999999-r1")

    def test_update_validates_repository_before_invoking_git(self) -> None:
        with mock.patch("libmpv_build.update.run_retry") as git:
            with self.assertRaisesRegex(ValueError, "HTTPS URL"):
                resolve_one(
                    (
                        "mpv",
                        {
                            "repository": "--upload-pack=unexpected",
                            "branch": "master",
                        },
                    ),
                    Path("unused"),
                )
            git.assert_not_called()

    def test_invalid_candidate_does_not_write_lock_or_workflow_outputs(self) -> None:
        original = load_lock().raw
        for field, value in (
            ("date", "2026-11-24"),
            ("targets", ["unknown-target"]),
        ):
            with self.subTest(field=field), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                lock_path = root / "dependencies.json"
                original_text = json.dumps(original) + "\n"
                lock_path.write_text(original_text, encoding="utf-8")
                workflow_output = root / "github-output"
                workflow_output.write_text("previous=value\n", encoding="utf-8")
                candidate = copy.deepcopy(original)
                candidate["dependencies"]["mpv"][field] = value
                with (
                    mock.patch(
                        "libmpv_build.update.resolve_upstream_snapshot",
                        return_value=candidate,
                    ),
                    self.assertRaises(ValueError),
                ):
                    run_update(
                        lock_path=lock_path,
                        cache_root=root / "cache",
                        root=root,
                        write=True,
                        github_output=workflow_output,
                    )
                self.assertEqual(lock_path.read_text(encoding="utf-8"), original_text)
                self.assertEqual(
                    workflow_output.read_text(encoding="utf-8"), "previous=value\n"
                )

    def test_release_notes_renders_diff_snapshot_and_checksums(self) -> None:
        current = copy.deepcopy(load_lock(ROOT / "dependencies.json").raw)
        current["dependencies"]["ffmpeg"]["version"] = "git-222222222222"
        current["dependencies"]["ffmpeg"]["commit"] = "2" * 40
        baseline = copy.deepcopy(current)
        baseline["dependencies"]["ffmpeg"]["version"] = "9.0"
        baseline["dependencies"]["ffmpeg"]["commit"] = "1" * 40
        baseline["dependencies"]["bzip2"] = {"version": "1.0.8", "commit": "0" * 40}
        baseline["toolchains"]["android"]["version"] = "r29"

        notes = generate_release_notes(
            current,
            "abc123  libmpv-b0841e8-r1-linux-x64.zip\n",
            tag="b0841e8-r1",
            commit="deadbeef",
            baseline=baseline,
            baseline_label="1111111-r1",
        )
        self.assertIn("Release `b0841e8-r1`", notes)
        self.assertIn("依赖变更明细（对比 `1111111-r1`）", notes)
        self.assertIn("| ffmpeg | 9.0 (`11111111`) | `222222222222` |", notes)
        self.assertIn("| bzip2 | 1.0.8 (`00000000`) | （移除） |", notes)
        self.assertIn("| toolchain:android | r29 | r30 |", notes)
        self.assertIn("当前依赖快照", notes)
        self.assertIn("libmpv-b0841e8-r1-linux-x64.zip", notes)

    def test_release_notes_falls_back_when_github_cli_is_unavailable(self) -> None:
        baseline = {"dependencies": {}}
        with mock.patch(
            "libmpv_build.release_notes.subprocess.run",
            side_effect=[
                FileNotFoundError("gh"),
                subprocess.CompletedProcess([], 0, json.dumps(baseline), ""),
            ],
        ) as run:
            self.assertEqual(resolve_baseline_lock(), (baseline, "HEAD~1"))
        self.assertIn("HEAD~1:dependencies.json", run.call_args.args[0])

    def test_release_notes_baseline_skips_prereleases_and_current_tag(self) -> None:
        baseline = {"dependencies": {"mpv": {"version": "git-aaaaaaa"}}}
        releases = [
            {"tagName": "bbbbbbb-r1", "isPrerelease": False},
            {"tagName": "0.43.0-rc1", "isPrerelease": True},
            {"tagName": "aaaaaaa-r1", "isPrerelease": False},
        ]
        with mock.patch(
            "libmpv_build.release_notes.subprocess.run",
            side_effect=[
                subprocess.CompletedProcess([], 0, json.dumps(releases), ""),
                subprocess.CompletedProcess([], 0, json.dumps(baseline), ""),
            ],
        ) as run:
            self.assertEqual(
                resolve_baseline_lock(current_tag="bbbbbbb-r1"),
                (baseline, "aaaaaaa-r1"),
            )
        self.assertIn("aaaaaaa-r1:dependencies.json", run.call_args.args[0])

    def test_update_rejects_removed_required_gitlink_instead_of_reusing_old_pin(
        self,
    ) -> None:
        lock = {
            "dependencies": {
                "freetype": {"commit": "1" * 40},
                "freetype_dlg": {
                    "commit": "2" * 40,
                    "pinFrom": {"parent": "freetype", "path": "subprojects/dlg"},
                },
            }
        }
        with (
            mock.patch("libmpv_build.update.gitlinks", return_value=[]),
            self.assertRaisesRegex(ValueError, "missing required submodules"),
        ):
            resolve_children(lock, Path("unused-cache"))

    def test_update_removes_stale_gitlink_records_before_repinning_parent(self) -> None:
        lock = {
            "dependencies": {
                "freetype": {
                    "commit": "1" * 40,
                    "targets": ["linux-x64"],
                },
                "freetype_old": {
                    "commit": "2" * 40,
                    "pinFrom": {
                        "type": "gitlink",
                        "parent": "freetype",
                        "path": "subprojects/old",
                    },
                },
            }
        }
        module = {
            "path": "subprojects/dlg",
            "repository": "https://example.com/dlg.git",
            "commit": "3" * 40,
        }
        with (
            mock.patch("libmpv_build.update.gitlinks", return_value=[module]),
            mock.patch(
                "libmpv_build.update.resolve_dependency",
                return_value={"commit": "3" * 40},
            ),
        ):
            resolve_children(lock, Path("unused-cache"))
        self.assertNotIn("freetype_old", lock["dependencies"])
        self.assertEqual(lock["dependencies"]["freetype_dlg"]["commit"], "3" * 40)

    def test_update_rejects_pin_name_collision_without_replacing_root_dependency(
        self,
    ) -> None:
        root_record = {"repository": "https://example.test/independent.git"}
        lock = {
            "dependencies": {
                "freetype": {"commit": "1" * 40, "targets": ["linux-x64"]},
                "freetype_dlg": root_record.copy(),
            }
        }
        with (
            mock.patch(
                "libmpv_build.update.gitlinks",
                return_value=[
                    {
                        "path": "subprojects/dlg",
                        "repository": "https://example.test/dlg.git",
                        "commit": "2" * 40,
                    }
                ],
            ),
            mock.patch("libmpv_build.update.resolve_dependency") as resolve,
            self.assertRaisesRegex(ValueError, "Pinned dependency name collision"),
        ):
            resolve_children(lock, Path("unused-cache"))
        resolve.assert_not_called()
        self.assertEqual(lock["dependencies"]["freetype_dlg"], root_record)

    def test_workflow_release_condition_respects_publish_policy(self) -> None:
        workflow = (ROOT / ".github/workflows/build.yml").read_text(encoding="utf-8")
        release = workflow.split("\n  release:\n", 1)[1]
        expression = " ".join(
            release.split("    if: >-\n", 1)[1].split("    runs-on:", 1)[0].split()
        )
        expression = expression.replace("&&", " and ").replace("||", " or ")
        for event, changed, publish, result, expected in (
            ("workflow_dispatch", "true", "never publish", "success", False),
            ("workflow_dispatch", "false", "never publish", "success", False),
            ("workflow_dispatch", "true", "Always publish", "success", True),
            ("workflow_dispatch", "false", "Always publish", "success", True),
            ("workflow_dispatch", "true", "only publish after updates", "success", True),
            ("workflow_dispatch", "false", "only publish after updates", "success", False),
            ("workflow_dispatch", "true", "only publish after updates", "failure", False),
            ("workflow_dispatch", "true", "Always publish", "failure", False),
            ("workflow_dispatch", "true", "Always publish", "skipped", False),
            ("workflow_dispatch", "true", "Always publish", "cancelled", False),
            ("schedule", "true", "", "success", True),
            ("schedule", "false", "", "success", False),
            ("schedule", "true", "", "failure", False),
            ("push", "true", "", "success", False),
        ):
            with self.subTest(
                event=event, changed=changed, publish=publish, result=result
            ):
                context = {
                    "github": SimpleNamespace(event_name=event),
                    "needs": SimpleNamespace(
                        prepare=SimpleNamespace(
                            outputs=SimpleNamespace(changed=changed)
                        ),
                        build=SimpleNamespace(result=result),
                    ),
                    "inputs": SimpleNamespace(publish=publish),
                }
                self.assertEqual(
                    eval(expression, {"__builtins__": {}}, context), expected
                )

    def test_workflow_prepare_waits_for_unit_tests_before_using_write_permissions(
        self,
    ) -> None:
        workflow = (ROOT / ".github/workflows/build.yml").read_text(encoding="utf-8")
        prepare = workflow.split("\n  prepare:\n", 1)[1].split("\n  build:\n", 1)[0]
        self.assertIn("    needs: test", prepare.splitlines())
        self.assertIn("\n      contents: write\n", prepare)

    def test_workflow_pushes_updates_to_selected_branch(self) -> None:
        workflow = (ROOT / ".github/workflows/build.yml").read_text(encoding="utf-8")
        self.assertIn("BRANCH: ${{ github.ref_name }}", workflow)
        push_command = next(
            line.strip()[5:]
            for line in workflow.splitlines()
            if line.strip().startswith("run: git push origin ")
        )
        branch = "feature-review"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            origin = root / "origin.git"
            work = root / "work"
            subprocess.run(["git", "init", "--bare", "--quiet", str(origin)], check=True)
            subprocess.run(["git", "init", "--quiet", str(work)], check=True)
            for args in (
                ("config", "user.name", "Workflow test"),
                ("config", "user.email", "workflow@example.invalid"),
                ("branch", "-M", branch),
            ):
                subprocess.run(["git", "-C", str(work), *args], check=True)
            (work / "dependencies.json").write_text("updated\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(work), "add", "dependencies.json"], check=True)
            subprocess.run(
                ["git", "-C", str(work), "commit", "--quiet", "-m", "Update snapshot"],
                check=True,
            )
            subprocess.run(
                ["git", "-C", str(work), "remote", "add", "origin", str(origin)],
                check=True,
            )

            env = {**os.environ, "BRANCH": branch}
            subprocess.run(
                ["bash", "-eu", "-c", push_command],
                cwd=work,
                env=env,
                check=True,
                capture_output=True,
                text=True,
            )
            remote_branches = subprocess.check_output(
                [
                    "git",
                    "--git-dir",
                    str(origin),
                    "for-each-ref",
                    "--format=%(refname:short)",
                    "refs/heads",
                ],
                text=True,
            ).splitlines()
            self.assertEqual(remote_branches, [branch])

    def test_snapshot_preserves_tarball_dependencies_without_git(self) -> None:
        raw = load_lock(ROOT / "dependencies.json").raw
        with (
            mock.patch(
                "libmpv_build.update.resolve_one",
                side_effect=lambda item, _cache, **_kwargs: item,
            ) as resolve_git,
            mock.patch("libmpv_build.update.resolve_children"),
        ):
            updated = resolve_upstream_snapshot(raw, Path("unused"))
        called_names = {call.args[0][0] for call in resolve_git.call_args_list}
        self.assertNotIn("libiconv", called_names)
        self.assertEqual(updated, raw)


if __name__ == "__main__":
    unittest.main()
