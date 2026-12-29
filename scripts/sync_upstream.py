"""Upstream synchronization helper for ok-ap-plus.

Standard-library-only CLI for checking upstream divergence, classifying changed
ok-ap modules, detecting file overlap risks, and safely aligning the current
branch plus the clean local ``main`` mirror with ``upstream/main``.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

MODULE_ORDER: tuple[str, ...] = (
    "tasks",
    "combat",
    "route_patrol",
    "core_gui",
    "templates_assets",
    "deps_config",
    "other",
)

DEPS_CONFIG_FILES: frozenset[str] = frozenset(
    {
        "pyproject.toml",
        "uv.lock",
        "requirements.txt",
        "src/config.py",
    }
)

TAG_VERSION_RE = re.compile(r"^v(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:[.-]?(.*))?$")


class SyncError(RuntimeError):
    """Raised when an upstream sync precondition or git operation fails."""


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


def run_git(
    args: Sequence[str],
    *,
    cwd: Path,
    check: bool = True,
) -> CommandResult:
    """Execute a git command in ``cwd`` and return UTF-8 decoded output."""
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    result = CommandResult(proc.returncode, proc.stdout.strip(), proc.stderr.strip())
    if check and result.returncode != 0:
        detail = result.stderr or result.stdout or f"exit code {result.returncode}"
        raise SyncError(f"git {' '.join(args)} failed: {detail}")
    return result


def resolve_repo_root(repo: Path | None) -> Path:
    """Resolve the git repository root directory."""
    start_dir = (repo or Path.cwd()).resolve()
    res = run_git(["rev-parse", "--show-toplevel"], cwd=start_dir)
    return Path(res.stdout).resolve()


def is_upstream_release_tag(tag: str) -> bool:
    """Return True for upstream ``v*`` release tags, excluding personal ``*-plus.*`` and ``*-plus-*`` tags."""
    return tag.startswith("v") and "-plus." not in tag and "-plus-" not in tag


def tag_sort_key(tag: str) -> tuple[int, int, int, int, str]:
    """Sort version tags numerically (e.g., v0.10.2 > v0.9.6)."""
    match = TAG_VERSION_RE.match(tag)
    if not match:
        return (0, 0, 0, 0, tag)
    major = int(match.group(1))
    minor = int(match.group(2) or 0)
    patch = int(match.group(3) or 0)
    suffix = match.group(4) or ""
    # Stable release (empty suffix) sorts after prerelease suffixes.
    is_stable = 1 if suffix == "" else 0
    return (major, minor, patch, is_stable, suffix)


def list_remote_upstream_tags(repo_root: Path, remote: str) -> list[str]:
    """Return upstream ``v*`` tags (excluding ``*-plus.*`` and ``*-plus-*``) present on ``remote``."""
    res = run_git(["ls-remote", "--tags", "--refs", remote, "refs/tags/v*"], cwd=repo_root)
    tags: list[str] = []
    for line in res.stdout.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        ref = parts[1]
        if ref.startswith("refs/tags/"):
            tag = ref.removeprefix("refs/tags/")
            if is_upstream_release_tag(tag):
                tags.append(tag)
    return sorted(set(tags), key=tag_sort_key)


def list_local_upstream_tags(repo_root: Path) -> list[str]:
    """Return local ``v*`` tags (excluding ``*-plus.*`` and ``*-plus-*``)."""
    res = run_git(["tag", "-l", "v*"], cwd=repo_root)
    tags = [t.strip() for t in res.stdout.splitlines() if t.strip() and is_upstream_release_tag(t.strip())]
    return sorted(set(tags), key=tag_sort_key)


def fetch_upstream(repo_root: Path, upstream: str, branch: str) -> list[str]:
    """Fetch ``upstream/<branch>`` and any missing upstream ``v*`` release tags."""
    run_git(
        ["fetch", "--no-tags", upstream, f"+refs/heads/{branch}:refs/remotes/{upstream}/{branch}"],
        cwd=repo_root,
    )
    remote_tags = list_remote_upstream_tags(repo_root, upstream)
    local_tags = set(list_local_upstream_tags(repo_root))
    missing_tags = [tag for tag in remote_tags if tag not in local_tags]
    if missing_tags:
        refspecs = [f"refs/tags/{tag}:refs/tags/{tag}" for tag in missing_tags]
        run_git(["fetch", "--no-tags", upstream, *refspecs], cwd=repo_root)
    return missing_tags


def get_current_branch(repo_root: Path) -> str:
    """Return current branch name, or ``HEAD`` when detached."""
    res = run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_root)
    return res.stdout


def is_working_tree_clean(repo_root: Path) -> bool:
    """Return True when the git working tree and index have no changes."""
    res = run_git(["status", "--porcelain"], cwd=repo_root)
    return res.stdout == ""


def list_commits(repo_root: Path, rev_range: str) -> list[dict[str, str]]:
    """Return commit entries in ``rev_range``."""
    res = run_git(["log", "--format=%H%x1f%h%x1f%s", rev_range], cwd=repo_root)
    commits: list[dict[str, str]] = []
    for line in res.stdout.splitlines():
        if not line:
            continue
        parts = line.split("\x1f", 2)
        if len(parts) == 3:
            commits.append({"sha": parts[0], "short_sha": parts[1], "subject": parts[2]})
    return commits


def list_diff_files(repo_root: Path, rev_range: str) -> list[str]:
    """Return sorted file paths modified across ``rev_range``."""
    res = run_git(["diff", "--name-only", rev_range], cwd=repo_root)
    return sorted({line.strip() for line in res.stdout.splitlines() if line.strip()})


def classify_ok_ap_path(file_path: str) -> str:
    """Classify a repo-relative path into an ok-ap functional module."""
    norm = file_path.replace("\\", "/").lstrip("./")
    if norm in DEPS_CONFIG_FILES:
        return "deps_config"
    if norm.startswith("src/tasks/"):
        return "tasks"
    if norm.startswith(("src/combat/", "src/char/")):
        return "combat"
    if norm.startswith(("src/route/", "src/patrol/")):
        return "route_patrol"
    if norm.startswith(("src/core/", "src/gui/", "src/patches/", "src/interaction/")):
        return "core_gui"
    if norm.startswith(("assets/", "ok_templates/")) or norm == "src/data/feature_list.py":
        return "templates_assets"
    return "other"


def classify_files(paths: Sequence[str]) -> dict[str, list[str]]:
    """Group file paths by ok-ap module category."""
    grouped: dict[str, list[str]] = {category: [] for category in MODULE_ORDER}
    for path in sorted(set(paths)):
        grouped[classify_ok_ap_path(path)].append(path)
    return grouped


def check_upstream(
    *,
    repo_root: Path,
    upstream: str = "upstream",
    branch: str = "main",
    no_fetch: bool = False,
) -> dict[str, object]:
    """Inspect divergence, module impact, and overlap risk against ``upstream/<branch>``."""
    fetched_tags: list[str] = []
    if not no_fetch:
        fetched_tags = fetch_upstream(repo_root, upstream, branch)

    upstream_ref = f"{upstream}/{branch}"
    current_branch = get_current_branch(repo_root)
    head_sha = run_git(["rev-parse", "HEAD"], cwd=repo_root).stdout
    upstream_sha = run_git(["rev-parse", upstream_ref], cwd=repo_root).stdout
    merge_base = run_git(["merge-base", "HEAD", upstream_ref], cwd=repo_root).stdout

    behind_commits = list_commits(repo_root, f"HEAD..{upstream_ref}")
    ahead_commits = list_commits(repo_root, f"{upstream_ref}..HEAD")

    upstream_changed_files = list_diff_files(repo_root, f"{merge_base}..{upstream_ref}")
    local_changed_files = list_diff_files(repo_root, f"{merge_base}..HEAD")
    overlap_files = sorted(set(upstream_changed_files) & set(local_changed_files))

    module_files = classify_files(upstream_changed_files)
    module_counts = {name: len(files) for name, files in module_files.items()}

    local_upstream_tags = list_local_upstream_tags(repo_root)
    latest_upstream_tag = local_upstream_tags[-1] if local_upstream_tags else None

    return {
        "repo_root": str(repo_root),
        "current_branch": current_branch,
        "head": head_sha,
        "head_short": head_sha[:7],
        "upstream_ref": upstream_ref,
        "upstream_sha": upstream_sha,
        "upstream_short": upstream_sha[:7],
        "latest_upstream_tag": latest_upstream_tag,
        "fetched_tags": fetched_tags,
        "working_tree_clean": is_working_tree_clean(repo_root),
        "behind_count": len(behind_commits),
        "behind_commits": behind_commits,
        "ahead_count": len(ahead_commits),
        "ahead_commits": ahead_commits,
        "upstream_changed_files": upstream_changed_files,
        "module_changes": module_files,
        "module_counts": module_counts,
        "local_changed_files": local_changed_files,
        "conflict_risk": "overlap" if overlap_files else "none",
        "overlap_files": overlap_files,
    }


def fast_forward_mirror_branch(repo_root: Path, upstream: str, branch: str, current_branch: str) -> str:
    """Fast-forward the local ``<branch>`` mirror to ``<upstream>/<branch>`` without touching other branches."""
    upstream_ref = f"refs/remotes/{upstream}/{branch}"
    local_ref = f"refs/heads/{branch}"
    upstream_sha = run_git(["rev-parse", upstream_ref], cwd=repo_root).stdout

    if current_branch == branch:
        before_sha = run_git(["rev-parse", "HEAD"], cwd=repo_root).stdout
        if before_sha == upstream_sha:
            return "up_to_date"
        run_git(["merge", "--ff-only", upstream_ref], cwd=repo_root)
        return "fast_forwarded"

    has_local_branch = (
        run_git(["show-ref", "--verify", "--quiet", local_ref], cwd=repo_root, check=False).returncode == 0
    )
    if not has_local_branch:
        run_git(["branch", branch, upstream_ref], cwd=repo_root)
        return "created"

    before_sha = run_git(["rev-parse", local_ref], cwd=repo_root).stdout
    if before_sha == upstream_sha:
        return "up_to_date"

    is_ancestor = (
        run_git(["merge-base", "--is-ancestor", local_ref, upstream_ref], cwd=repo_root, check=False).returncode == 0
    )
    if not is_ancestor:
        raise SyncError(
            f"Local mirror branch '{branch}' has diverged from '{upstream}/{branch}'. "
            "Refusing to overwrite; keep the mirror branch strictly fast-forward only."
        )

    run_git(["fetch", ".", f"{upstream_ref}:{local_ref}"], cwd=repo_root)
    return "fast_forwarded"


def list_unmerged_files(repo_root: Path) -> list[str]:
    """Return sorted file paths currently in merge/rebase conflict state."""
    res = run_git(["diff", "--name-only", "--diff-filter=U"], cwd=repo_root, check=False)
    return sorted({line.strip() for line in res.stdout.splitlines() if line.strip()})


def run_offline_tests(repo_root: Path) -> CommandResult:
    """Run offline regression tests for ``sync_upstream``."""
    test_file = repo_root / "tests" / "test_sync_upstream.py"
    if not test_file.is_file():
        raise SyncError(f"Offline test suite not found: {test_file}")
    proc = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_sync_upstream.py"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return CommandResult(proc.returncode, proc.stdout.strip(), proc.stderr.strip())


def push_synced_refs(
    *,
    repo_root: Path,
    origin: str,
    branch: str,
    current_branch: str,
    strategy: str,
) -> dict[str, object]:
    """Push fast-forwarded mirror branch, new upstream release tags, and current branch."""
    run_git(["push", origin, branch], cwd=repo_root)

    local_tags = list_local_upstream_tags(repo_root)
    origin_tags = set(list_remote_upstream_tags(repo_root, origin))
    tags_to_push = [tag for tag in local_tags if tag not in origin_tags]
    if tags_to_push:
        run_git(["push", origin, *tags_to_push], cwd=repo_root)

    pushed_current = False
    if current_branch != branch:
        if strategy == "rebase":
            run_git(["push", "--force-with-lease", origin, current_branch], cwd=repo_root)
        else:
            run_git(["push", origin, current_branch], cwd=repo_root)
        pushed_current = True

    return {
        "mirror_branch": branch,
        "pushed_tags": tags_to_push,
        "pushed_current_branch": current_branch if pushed_current else None,
        "force_with_lease": strategy == "rebase" and pushed_current,
    }


def sync_upstream(
    *,
    repo_root: Path,
    strategy: str = "rebase",
    push: bool = False,
    skip_tests: bool = False,
    upstream: str = "upstream",
    origin: str = "origin",
    branch: str = "main",
) -> tuple[int, dict[str, object]]:
    """Align current branch and local mirror ``<branch>`` with ``<upstream>/<branch>``."""
    if strategy not in {"rebase", "merge"}:
        raise SyncError(f"Unsupported strategy: {strategy}")

    if not is_working_tree_clean(repo_root):
        return (
            1,
            {
                "status": "dirty_working_tree",
                "error": "Working tree is not clean. Commit or stash local changes before syncing.",
            },
        )

    current_branch = get_current_branch(repo_root)
    if current_branch == "HEAD":
        return (
            1,
            {
                "status": "detached_head",
                "error": "Detached HEAD is not supported. Checkout a branch before syncing.",
            },
        )

    fetched_tags = fetch_upstream(repo_root, upstream, branch)
    upstream_ref = f"{upstream}/{branch}"
    behind_commits = list_commits(repo_root, f"HEAD..{upstream_ref}")

    if not behind_commits:
        mirror_status = fast_forward_mirror_branch(repo_root, upstream, branch, current_branch)
        return (
            0,
            {
                "status": "up_to_date",
                "current_branch": current_branch,
                "upstream_ref": upstream_ref,
                "head": run_git(["rev-parse", "HEAD"], cwd=repo_root).stdout,
                "mirror_status": mirror_status,
                "fetched_tags": fetched_tags,
            },
        )

    if current_branch == branch:
        align_res = run_git(["merge", "--ff-only", upstream_ref], cwd=repo_root, check=False)
        if align_res.returncode != 0:
            return (
                1,
                {
                    "status": "mirror_diverged",
                    "error": align_res.stderr or align_res.stdout,
                },
            )
    elif strategy == "rebase":
        align_res = run_git(["rebase", upstream_ref], cwd=repo_root, check=False)
        if align_res.returncode != 0:
            conflicts = list_unmerged_files(repo_root)
            run_git(["rebase", "--abort"], cwd=repo_root, check=False)
            return (
                1,
                {
                    "status": "conflict",
                    "strategy": strategy,
                    "rolled_back": True,
                    "conflict_files": conflicts,
                    "error": align_res.stderr or align_res.stdout or "Rebase conflict detected and aborted.",
                },
            )
    else:
        align_res = run_git(["merge", "--no-edit", upstream_ref], cwd=repo_root, check=False)
        if align_res.returncode != 0:
            conflicts = list_unmerged_files(repo_root)
            run_git(["merge", "--abort"], cwd=repo_root, check=False)
            return (
                1,
                {
                    "status": "conflict",
                    "strategy": strategy,
                    "rolled_back": True,
                    "conflict_files": conflicts,
                    "error": align_res.stderr or align_res.stdout or "Merge conflict detected and aborted.",
                },
            )

    mirror_status = fast_forward_mirror_branch(repo_root, upstream, branch, current_branch)

    tests_status = "skipped"
    if not skip_tests:
        test_res = run_offline_tests(repo_root)
        if test_res.returncode != 0:
            return (
                1,
                {
                    "status": "tests_failed",
                    "current_branch": current_branch,
                    "strategy": strategy,
                    "mirror_status": mirror_status,
                    "error": test_res.stderr or test_res.stdout or "Offline tests failed.",
                },
            )
        tests_status = "passed"

    push_summary: dict[str, object] | None = None
    if push:
        push_summary = push_synced_refs(
            repo_root=repo_root,
            origin=origin,
            branch=branch,
            current_branch=current_branch,
            strategy=strategy,
        )

    return (
        0,
        {
            "status": "synced",
            "current_branch": current_branch,
            "strategy": strategy,
            "upstream_ref": upstream_ref,
            "head": run_git(["rev-parse", "HEAD"], cwd=repo_root).stdout,
            "synced_commit_count": len(behind_commits),
            "mirror_status": mirror_status,
            "fetched_tags": fetched_tags,
            "tests": tests_status,
            "push": push_summary,
        },
    )


def format_check_report(data: dict[str, object]) -> str:
    """Format ``check`` output for terminal reading."""
    lines = [
        f"Branch: {data['current_branch']} ({data['head_short']})",
        f"Upstream: {data['upstream_ref']} ({data['upstream_short']})",
        f"Latest upstream tag: {data['latest_upstream_tag'] or 'none'}",
        f"Working tree clean: {'yes' if data['working_tree_clean'] else 'no'}",
        f"Behind upstream: {data['behind_count']} | Ahead of upstream: {data['ahead_count']}",
        f"Conflict risk: {data['conflict_risk']}",
    ]

    behind_commits = data["behind_commits"]
    if isinstance(behind_commits, list) and behind_commits:
        lines.append("\nBehind commits:")
        for item in behind_commits:
            if isinstance(item, dict):
                lines.append(f"  - {item['short_sha']} {item['subject']}")

    ahead_commits = data["ahead_commits"]
    if isinstance(ahead_commits, list) and ahead_commits:
        lines.append("\nAhead commits:")
        for item in ahead_commits:
            if isinstance(item, dict):
                lines.append(f"  - {item['short_sha']} {item['subject']}")

    module_counts = data["module_counts"]
    if isinstance(module_counts, dict):
        non_empty = [(k, v) for k, v in module_counts.items() if isinstance(v, int) and v > 0]
        if non_empty:
            lines.append("\nUpstream changed files by ok-ap module:")
            for module_name, count in non_empty:
                lines.append(f"  - {module_name}: {count}")

    overlap_files = data["overlap_files"]
    if isinstance(overlap_files, list) and overlap_files:
        lines.append("\nPotential overlap files:")
        for path in overlap_files:
            lines.append(f"  - {path}")

    return "\n".join(lines)


def format_sync_report(data: dict[str, object]) -> str:
    """Format ``sync`` output for terminal reading."""
    status = data.get("status", "unknown")
    lines = [f"Sync status: {status}"]
    if "current_branch" in data:
        lines.append(f"Branch: {data['current_branch']}")
    if "strategy" in data:
        lines.append(f"Strategy: {data['strategy']}")
    if "mirror_status" in data:
        lines.append(f"Mirror branch: {data['mirror_status']}")
    if "tests" in data:
        lines.append(f"Offline tests: {data['tests']}")
    if data.get("push"):
        lines.append(f"Push: {json.dumps(data['push'], ensure_ascii=False)}")
    conflict_files = data.get("conflict_files")
    if isinstance(conflict_files, list) and conflict_files:
        lines.append("Conflict files (rolled back cleanly):")
        for path in conflict_files:
            lines.append(f"  - {path}")
    if data.get("error"):
        lines.append(f"Error: {data['error']}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="ok-ap-plus upstream alignment tool")
    parser.add_argument("--repo", type=Path, default=None, help="Path inside git repository (default: cwd)")

    subparsers = parser.add_subparsers(dest="command", required=True)

    check_p = subparsers.add_parser("check", help="Check upstream updates, module impact, and overlap risk")
    check_p.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    check_p.add_argument("--no-fetch", action="store_true", help="Skip git fetch before inspecting")
    check_p.add_argument("--upstream", default="upstream", help="Upstream remote name (default: upstream)")
    check_p.add_argument("--branch", default="main", help="Upstream branch name (default: main)")

    sync_p = subparsers.add_parser("sync", help="Align current branch and local mirror branch to upstream")
    sync_p.add_argument("--strategy", choices=("rebase", "merge"), default="rebase", help="Alignment strategy")
    sync_p.add_argument("--push", action="store_true", help="Push mirror branch, upstream tags, and current branch")
    sync_p.add_argument("--skip-tests", action="store_true", help="Skip offline regression tests after alignment")
    sync_p.add_argument("--upstream", default="upstream", help="Upstream remote name (default: upstream)")
    sync_p.add_argument("--origin", default="origin", help="Origin remote name (default: origin)")
    sync_p.add_argument("--branch", default="main", help="Upstream/mirror branch name (default: main)")
    sync_p.add_argument("--json", action="store_true", help="Output machine-readable JSON")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        repo_root = resolve_repo_root(args.repo)
        if args.command == "check":
            report = check_upstream(
                repo_root=repo_root,
                upstream=args.upstream,
                branch=args.branch,
                no_fetch=args.no_fetch,
            )
            if args.json:
                print(json.dumps(report, ensure_ascii=False, indent=2))
            else:
                print(format_check_report(report))
            return 0

        code, result = sync_upstream(
            repo_root=repo_root,
            strategy=args.strategy,
            push=args.push,
            skip_tests=args.skip_tests,
            upstream=args.upstream,
            origin=args.origin,
            branch=args.branch,
        )
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print(format_sync_report(result))
        return code
    except SyncError as exc:
        if getattr(args, "json", False):
            print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False, indent=2))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
