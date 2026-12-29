"""Offline unit tests for scripts/sync_upstream.py."""

from __future__ import annotations

import io
import json
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from scripts import sync_upstream


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed ({proc.returncode}): {proc.stderr or proc.stdout}")
    return proc.stdout.strip()


def _write_commit(repo: Path, files: dict[str, str], message: str) -> str:
    for rel_path, content in files.items():
        full_path = repo / rel_path
        full_path.parent.mkdir(parents=True, exist_ok=True)
        full_path.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


class SyncUpstreamTestCase(unittest.TestCase):
    _base_tmp: tempfile.TemporaryDirectory[str]
    _base_root: Path

    @classmethod
    def setUpClass(cls) -> None:
        cls._base_tmp = tempfile.TemporaryDirectory()
        cls._base_root = Path(cls._base_tmp.name)

        upstream_bare = cls._base_root / "upstream.git"
        origin_bare = cls._base_root / "origin.git"
        upstream_work = cls._base_root / "upstream-work"
        work = cls._base_root / "work"

        _git(cls._base_root, "init", "--bare", "--initial-branch=main", str(upstream_bare))
        _git(cls._base_root, "init", "--bare", "--initial-branch=main", str(origin_bare))

        _git(cls._base_root, "clone", str(upstream_bare), str(upstream_work))
        cls._configure_identity(upstream_work)
        _git(upstream_work, "checkout", "-B", "main")
        _write_commit(
            upstream_work,
            {
                "README.md": "ok-ap base\n",
                "src/tasks/daily.py": "VALUE = 1\n",
                "src/config.py": "CONFIG = {}\n",
            },
            "chore: initial upstream commit",
        )
        _git(upstream_work, "tag", "v0.10.1")
        _git(upstream_work, "push", "-u", "origin", "main", "--tags")

        # Mirror base state to origin bare repo (main + plus + local-dev + a plus tag).
        _git(cls._base_root, "clone", str(upstream_bare), str(work))
        cls._configure_identity(work)
        _git(work, "remote", "rename", "origin", "upstream")
        _git(work, "remote", "add", "origin", str(origin_bare))
        _git(work, "checkout", "-B", "main", "upstream/main")
        _git(work, "checkout", "-B", "plus", "main")
        _git(work, "checkout", "-B", "local-dev", "plus")
        _git(work, "tag", "v0.10.1-plus.1")
        _git(work, "push", "origin", "main", "plus", "local-dev", "v0.10.1", "v0.10.1-plus.1")

    @classmethod
    def tearDownClass(cls) -> None:
        cls._base_tmp.cleanup()

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

        self.upstream_bare = self.root / "upstream.git"
        self.origin_bare = self.root / "origin.git"
        self.upstream_work = self.root / "upstream-work"
        self.work = self.root / "work"

        for name in ("upstream.git", "origin.git", "upstream-work", "work"):
            shutil.copytree(self._base_root / name, self.root / name)

        _git(self.upstream_work, "remote", "set-url", "origin", str(self.upstream_bare))
        _git(self.work, "remote", "set-url", "upstream", str(self.upstream_bare))
        _git(self.work, "remote", "set-url", "origin", str(self.origin_bare))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    @staticmethod
    def _configure_identity(repo: Path) -> None:
        _git(repo, "config", "user.name", "Test User")
        _git(repo, "config", "user.email", "test@example.com")

    def _push_upstream_commit(
        self,
        files: dict[str, str],
        message: str,
        tag: str | None = None,
    ) -> str:
        sha = _write_commit(self.upstream_work, files, message)
        if tag:
            _git(self.upstream_work, "tag", tag)
        _git(self.upstream_work, "push", "origin", "main")
        if tag:
            _git(self.upstream_work, "push", "origin", tag)
        return sha

    def test_check_reports_divergence_module_classification_and_no_overlap(self) -> None:
        # Local commit on an independent extension file.
        _write_commit(self.work, {"docs/PLUS_DEV_GUIDE.md": "guide\n"}, "docs: add plus guide")
        _git(self.work, "push", "origin", "local-dev")

        # Upstream commits spanning all six ok-ap module buckets plus other.
        self._push_upstream_commit(
            {
                "src/tasks/home.py": "# home task\n",
                "src/combat/combo.py": "# combo\n",
                "src/char/starborn.py": "# char\n",
                "src/route/nav.py": "# route\n",
                "src/patrol/runner.py": "# patrol\n",
                "src/core/window.py": "# core\n",
                "src/gui/panel.py": "# gui\n",
                "src/patches/hook.py": "# patch\n",
                "src/interaction/input.py": "# interaction\n",
                "assets/templates/btn.png": "png\n",
                "ok_templates/coco.json": "{}\n",
                "src/data/feature_list.py": "# features\n",
                "pyproject.toml": "# deps\n",
                "uv.lock": "# lock\n",
                "requirements.txt": "# req\n",
                "src/config.py": "CONFIG = {'v': 2}\n",
                "README.md": "updated readme\n",
            },
            "feat: upstream multi-module update",
            tag="v0.10.2",
        )

        report = sync_upstream.check_upstream(repo_root=self.work)

        self.assertEqual(report["current_branch"], "local-dev")
        self.assertTrue(report["working_tree_clean"])
        self.assertEqual(report["latest_upstream_tag"], "v0.10.2")
        self.assertEqual(report["behind_count"], 1)
        self.assertEqual(report["ahead_count"], 1)
        self.assertEqual(report["conflict_risk"], "none")
        self.assertEqual(report["overlap_files"], [])

        module_counts = report["module_counts"]
        assert isinstance(module_counts, dict)
        self.assertEqual(module_counts["tasks"], 1)
        self.assertEqual(module_counts["combat"], 2)
        self.assertEqual(module_counts["route_patrol"], 2)
        self.assertEqual(module_counts["core_gui"], 4)
        self.assertEqual(module_counts["templates_assets"], 3)
        self.assertEqual(module_counts["deps_config"], 4)
        self.assertEqual(module_counts["other"], 1)

    def test_check_detects_file_overlap_and_dirty_tree(self) -> None:
        _write_commit(self.work, {"src/tasks/daily.py": "VALUE = 100\n"}, "feat: local tweak")
        self._push_upstream_commit({"src/tasks/daily.py": "VALUE = 200\n"}, "fix: upstream tweak")
        (self.work / "untracked.tmp").write_text("dirty\n", encoding="utf-8")

        report = sync_upstream.check_upstream(repo_root=self.work)

        self.assertFalse(report["working_tree_clean"])
        self.assertEqual(report["conflict_risk"], "overlap")
        self.assertEqual(report["overlap_files"], ["src/tasks/daily.py"])

    def test_sync_rebase_fast_forwards_main_and_pushes(self) -> None:
        _write_commit(self.work, {"scripts/my_ext.py": "# ext\n"}, "feat: local extension")
        _git(self.work, "push", "origin", "local-dev")

        upstream_sha = self._push_upstream_commit(
            {"src/tasks/new_task.py": "# new\n"},
            "feat: upstream new task",
            tag="v0.10.2",
        )
        # Ensure upstream *-plus.* tag (if any ever existed) is excluded from tag push.
        _git(self.upstream_work, "tag", "v0.10.2-plus.99")
        _git(self.upstream_work, "push", "origin", "v0.10.2-plus.99")
        # Ensure personal -plus-YYYYMMDD release tags are excluded from tag push too.
        _git(self.upstream_work, "tag", "v0.10.2-plus-20261230")
        _git(self.upstream_work, "push", "origin", "v0.10.2-plus-20261230")

        code, result = sync_upstream.sync_upstream(
            repo_root=self.work,
            strategy="rebase",
            push=True,
            skip_tests=True,
        )

        self.assertEqual(code, 0)
        self.assertEqual(result["status"], "synced")
        self.assertEqual(result["strategy"], "rebase")
        self.assertEqual(result["mirror_status"], "fast_forwarded")

        # Local and origin main both fast-forwarded to upstream_sha.
        self.assertEqual(_git(self.work, "rev-parse", "main"), upstream_sha)
        self.assertEqual(_git(self.origin_bare, "rev-parse", "refs/heads/main"), upstream_sha)

        # local-dev has upstream_sha as immediate parent of the replayed local commit.
        self.assertEqual(_git(self.work, "rev-parse", "HEAD~1"), upstream_sha)
        self.assertEqual(
            _git(self.origin_bare, "rev-parse", "refs/heads/local-dev"),
            _git(self.work, "rev-parse", "HEAD"),
        )

        # v0.10.2 tag pushed to origin, while upstream's v0.10.2-plus.99 was ignored.
        origin_tags = _git(self.origin_bare, "tag", "-l").splitlines()
        self.assertIn("v0.10.2", origin_tags)
        self.assertIn("v0.10.1-plus.1", origin_tags)
        self.assertNotIn("v0.10.2-plus.99", origin_tags)
        self.assertNotIn("v0.10.2-plus-20261230", origin_tags)

    def test_is_upstream_release_tag_excludes_personal_plus_formats(self) -> None:
        self.assertTrue(sync_upstream.is_upstream_release_tag("v0.12.5"))
        self.assertFalse(sync_upstream.is_upstream_release_tag("v0.10.1-plus.1"))
        self.assertFalse(sync_upstream.is_upstream_release_tag("v0.12.4-plus-20261229"))

    def test_sync_merge_strategy_and_push(self) -> None:
        _write_commit(self.work, {"scripts/my_ext.py": "# ext\n"}, "feat: local extension")
        _git(self.work, "push", "origin", "local-dev")
        upstream_sha = self._push_upstream_commit(
            {"src/tasks/merge_task.py": "# task\n"},
            "feat: upstream merge target",
            tag="v0.10.3",
        )

        code, result = sync_upstream.sync_upstream(
            repo_root=self.work,
            strategy="merge",
            push=True,
            skip_tests=True,
        )

        self.assertEqual(code, 0)
        self.assertEqual(result["status"], "synced")
        self.assertEqual(result["strategy"], "merge")
        self.assertEqual(_git(self.work, "rev-parse", "main"), upstream_sha)
        parents = _git(self.work, "rev-list", "--parents", "-n", "1", "HEAD").split()
        self.assertEqual(len(parents), 3)  # merge commit has 2 parents
        self.assertEqual(parents[2], upstream_sha)
        self.assertEqual(
            _git(self.origin_bare, "rev-parse", "refs/heads/local-dev"),
            _git(self.work, "rev-parse", "HEAD"),
        )

    def test_sync_returns_up_to_date_when_no_upstream_commits(self) -> None:
        code, result = sync_upstream.sync_upstream(repo_root=self.work, skip_tests=True)
        self.assertEqual(code, 0)
        self.assertEqual(result["status"], "up_to_date")

    def test_sync_conflict_auto_aborts_for_rebase_and_merge(self) -> None:
        _write_commit(self.work, {"src/tasks/daily.py": "VALUE = 'local'\n"}, "feat: local conflict")
        self._push_upstream_commit({"src/tasks/daily.py": "VALUE = 'upstream'\n"}, "fix: upstream conflict")
        head_before = _git(self.work, "rev-parse", "HEAD")

        for strategy in ("rebase", "merge"):
            with self.subTest(strategy=strategy):
                code, result = sync_upstream.sync_upstream(
                    repo_root=self.work,
                    strategy=strategy,
                    skip_tests=True,
                )
                self.assertEqual(code, 1)
                self.assertEqual(result["status"], "conflict")
                self.assertTrue(result["rolled_back"])
                self.assertEqual(result["conflict_files"], ["src/tasks/daily.py"])
                self.assertEqual(_git(self.work, "rev-parse", "HEAD"), head_before)
                self.assertTrue(sync_upstream.is_working_tree_clean(self.work))

    def test_sync_refuses_dirty_working_tree(self) -> None:
        (self.work / "README.md").write_text("dirty modification\n", encoding="utf-8")
        self._push_upstream_commit({"src/tasks/fresh.py": "# fresh\n"}, "feat: fresh")

        code, result = sync_upstream.sync_upstream(repo_root=self.work, skip_tests=True)
        self.assertEqual(code, 1)
        self.assertEqual(result["status"], "dirty_working_tree")

    def test_sync_runs_offline_tests_unless_skipped(self) -> None:
        _write_commit(
            self.work,
            {
                "tests/test_sync_upstream.py": (
                    "import unittest\n"
                    "class DummyTest(unittest.TestCase):\n"
                    "    def test_ok(self):\n"
                    "        self.assertTrue(True)\n"
                )
            },
            "test: add passing dummy test",
        )
        self._push_upstream_commit({"src/tasks/passed.py": "# ok\n"}, "feat: upstream ok")

        code, result = sync_upstream.sync_upstream(repo_root=self.work, skip_tests=False)
        self.assertEqual(code, 0)
        self.assertEqual(result["tests"], "passed")

    def test_cli_check_json_output(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = sync_upstream.main(["--repo", str(self.work), "check", "--json", "--no-fetch"])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["current_branch"], "local-dev")
        self.assertEqual(payload["conflict_risk"], "none")


if __name__ == "__main__":
    unittest.main()
