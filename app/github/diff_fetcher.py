"""Bounded PR snapshot and exact new-side line mapping."""

import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from app.config import Settings
from app.github.client import GitHubClient


class StaleReview(Exception):
    pass


@dataclass
class FileChange:
    filename: str
    status: str
    additions: int
    deletions: int
    changes: int
    patch: str | None = None
    previous_filename: str | None = None
    sha: str | None = None
    added_lines: dict[int, str] = field(default_factory=dict)
    removed_lines: dict[int, str] = field(default_factory=dict)
    complete: bool = False


@dataclass
class PRDiff:
    pr_number: int
    base_sha: str
    head_sha: str
    total_additions: int
    total_deletions: int
    total_changes: int
    files_changed: int
    file_changes: list[FileChange]
    unified_diff: str
    size_category: str
    complete: bool = True
    omissions: list[str] = field(default_factory=list)
    title: str = ""
    description: str = ""
    draft: bool = False
    private: bool = False


_HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def patch_lines(patch: str) -> tuple[dict[int, str], dict[int, str]]:
    added, removed = {}, {}
    old = new = None
    for line in patch.split("\n"):
        hunk = _HUNK.match(line)
        if hunk:
            old, new = map(int, hunk.groups())
        elif old is not None and new is not None:
            if line.startswith("+"):
                added[new] = line[1:]
                new += 1
            elif line.startswith("-"):
                removed[old] = line[1:]
                old += 1
            elif line.startswith(" "):
                old += 1
                new += 1
    return added, removed


def valid_path(path: str) -> bool:
    p = PurePosixPath(path)
    return (
        bool(path) and not p.is_absolute() and ".." not in p.parts and "\\" not in path and "\x00" not in path
    )


def excluded(path: str) -> bool:
    p = PurePosixPath(path)
    return (
        not valid_path(path)
        or any(s in {"node_modules", "vendor", "dist", "build", ".git", "__pycache__"} for s in p.parts)
        or p.name in {"package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock"}
        or p.name.startswith(".env")
        or p.suffix.lower() in {".pem", ".key", ".pyc", ".png", ".jpg", ".zip", ".pdf"}
    )


class DiffFetcher:
    def __init__(self, github_client: GitHubClient, settings: Settings):
        self.github_client = github_client
        self.settings = settings

    async def current(self, owner, repo, pr_number, expected_head, expected_base, **auth):
        data = await self.github_client.get_pull_request(owner, repo, pr_number, **auth)
        if (
            data.get("state") != "open"
            or data.get("head", {}).get("sha") != expected_head
            or data.get("base", {}).get("sha") != expected_base
        ):
            raise StaleReview("PR revision changed")
        return data

    async def fetch_pr_diff(self, owner, repo, pr_number, expected_head, expected_base, **auth):
        pr = await self.current(owner, repo, pr_number, expected_head, expected_base, **auth)
        files = await self.github_client.get_pull_request_files(
            owner, repo, pr_number, limit=self.settings.MAX_FILES_PER_PR, **auth
        )
        await self.current(owner, repo, pr_number, expected_head, expected_base, **auth)
        omissions = []
        if len(files) != pr["changed_files"]:
            omissions.append("File limit or incomplete GitHub file listing")
        changes = []
        total_bytes = 0
        for raw in files:
            path = raw["filename"]
            patch = raw.get("patch")
            f = FileChange(
                path,
                raw["status"],
                raw["additions"],
                raw["deletions"],
                raw["changes"],
                patch,
                raw.get("previous_filename"),
                raw.get("sha"),
            )
            if (
                excluded(path)
                or not patch
                or total_bytes + len(patch.encode()) > self.settings.MAX_DIFF_SIZE_BYTES
            ):
                omissions.append(f"Skipped or unavailable patch: {path}")
                f.patch = None
            else:
                f.added_lines, f.removed_lines = patch_lines(patch)
                f.complete = len(f.added_lines) == f.additions and len(f.removed_lines) == f.deletions
                if not f.complete:
                    omissions.append(f"Incomplete patch: {path}")
                total_bytes += len(patch.encode())
            changes.append(f)
        total = pr["additions"] + pr["deletions"]
        return PRDiff(
            pr_number,
            expected_base,
            expected_head,
            pr["additions"],
            pr["deletions"],
            total,
            pr["changed_files"],
            changes,
            "\n".join(f"diff --git a/{f.filename} b/{f.filename}\n{f.patch}" for f in changes if f.patch),
            "large" if total >= self.settings.LARGE_DIFF_THRESHOLD_LINES else "small",
            not omissions,
            omissions,
            pr.get("title", ""),
            pr.get("body") or "",
            pr.get("draft", False),
            pr.get("base", {}).get("repo", {}).get("private", False),
        )
