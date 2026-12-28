"""Read-only, commit-pinned PR evidence collector. Python 3.10+, Git, no pip required."""

import argparse
import ast
import collections
import difflib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

MAX_SOURCE = 120_000
MAX_LINES = 4000
MAX_PATCH = 16_000
MAX_TOTAL_PATCH = 96_000
MAX_FINDINGS = 200
MAX_FILES = 40
SECRET_PATH = re.compile(
    r"(^|/)(\.env(?:\..*)?|\.npmrc|\.pypirc|\.netrc|id_(?:rsa|ed25519)|"
    r"credentials(?:\.[^/]*)?|secrets?(?:\.[^/]*)?)(/|$)|\.(?:pem|key|p12|pfx|jks)$",
    re.I,
)
SECRET_TEXT = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|"
    r"(?:gh[pousr]_|github_pat_|sk-[A-Za-z0-9_-]{10,}|AKIA[A-Z0-9]{16})|"
    r"(?i:password|passwd|api[_-]?key|access[_-]?token|client[_-]?secret|secret|token)"
    r"\s*['\"]?\s*[:=]\s*['\"][^'\"]{6,}",
)
GENERATED = re.compile(
    r"(^|/)(node_modules|vendor|dist|build|\.venv|__pycache__)/|"
    r"(^|/)(package-lock\.json|yarn\.lock|pnpm-lock\.yaml|poetry\.lock)$"
)


class ReviewError(Exception):
    pass


class Collector:
    def __init__(self, repo, deadline, use_tools=True):
        self.repo = Path(repo).resolve()
        self.deadline = deadline
        self.use_tools = use_tools
        # Never resolve executables from the target repository or relative PATH entries.
        paths = []
        for part in os.get_exec_path():
            path = Path(part)
            if path.is_absolute() and not path.resolve().is_relative_to(self.repo):
                paths.append(str(path))
        self.path = os.pathsep.join(paths)
        self.git_path = shutil.which("git", path=self.path)
        if not self.git_path or Path(self.git_path).resolve().is_relative_to(self.repo):
            raise ReviewError("Trusted Git executable not found outside the target repository")

    def run(self, exe, args, cwd, timeout=5, extra_env=None):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise ReviewError("Review time budget exhausted")
        env = {
            "PATH": self.path,
            "HOME": str(cwd) if exe != self.git_path else os.devnull,
            "LC_ALL": "C.UTF-8",
            "PYTHONNOUSERSITE": "1",
        }
        if os.name == "nt" and os.environ.get("SYSTEMROOT"):
            env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
        env.update(extra_env or {})
        try:
            return subprocess.run(  # nosec B603
                [exe, *args],
                cwd=cwd,
                env=env,
                capture_output=True,
                timeout=min(timeout, remaining),
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ReviewError("Command unavailable or timed out") from exc

    def git(self, *args):
        result = self.run(
            self.git_path,
            ["--no-pager", "--no-optional-locks", "--literal-pathspecs", "-c", "core.fsmonitor=false", *args],
            self.repo,
            extra_env={
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_NO_LAZY_FETCH": "1",
                "GIT_ALLOW_PROTOCOL": "",
                "GIT_PROTOCOL_FROM_USER": "0",
                "GIT_NO_REPLACE_OBJECTS": "1",
                "GIT_OPTIONAL_LOCKS": "0",
            },
        )
        if result.returncode != 0 or len(result.stdout) > 2_000_000:
            raise ReviewError("Git object unavailable or output limit exceeded")
        return result.stdout

    def commit(self, ref):
        value = self.git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}")
        sha = value.decode("ascii").strip()
        if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", sha):
            raise ReviewError("Invalid commit object")
        return sha

    def changed(self, base, head):
        raw = self.git(
            "diff-tree",
            "--no-commit-id",
            "-r",
            "--name-status",
            "-z",
            "--no-ext-diff",
            "--no-textconv",
            "-M",
            base,
            head,
        )
        fields = collections.deque(raw.rstrip(b"\0").split(b"\0") if raw else [])
        while fields:
            status = fields.popleft().decode("ascii")
            first = fields.popleft().decode("utf-8", errors="surrogateescape")
            if status.startswith(("R", "C")):
                yield status, first, fields.popleft().decode("utf-8", errors="surrogateescape")
            else:
                yield status, None if status == "A" else first, first

    def read_blob(self, sha, path):
        entry = self.git("ls-tree", "-z", sha, "--", path)
        if not entry or b"\t" not in entry:
            raise ReviewError("Source missing")
        mode, kind, oid = entry.split(b"\t", 1)[0].split()
        if mode not in (b"100644", b"100755") or kind != b"blob":
            raise ReviewError("Non-regular file (symlink, submodule or tree)")
        oid = oid.decode("ascii")
        if int(self.git("cat-file", "-s", oid)) > MAX_SOURCE:
            raise ReviewError("Source exceeds size limit")
        raw = self.git("cat-file", "blob", oid)
        if b"\0" in raw or len(raw) > MAX_SOURCE:
            raise ReviewError("Binary or oversized source")
        try:
            source = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ReviewError("Non-UTF-8 source") from exc
        if len(source.splitlines()) > MAX_LINES:
            raise ReviewError("Source exceeds line limit")
        if SECRET_TEXT.search(source):
            raise ReviewError("Potential credential detected; source withheld")
        return source

    def analyzer(self, tool, args, root):
        if not self.use_tools:
            return "disabled", []
        exe = shutil.which(tool, path=self.path)
        if not exe or Path(exe).resolve().is_relative_to(self.repo):
            return "unavailable", []
        try:
            result = self.run(exe, args, root, timeout=4)
            if result.returncode not in (0, 1) or len(result.stdout) > 1_000_000:
                raise ReviewError("Invalid analyzer result")
            data = json.loads(result.stdout)
            if tool == "ruff":
                hits = [
                    (
                        x["code"] or "syntax",
                        x["location"]["row"],
                        "high" if x["code"] in ("F821", "E999", "invalid-syntax") else "low",
                        x["message"],
                    )
                    for x in data
                ]
            elif tool == "bandit":
                if data.get("errors"):
                    raise ReviewError("Bandit scan incomplete")
                hits = [
                    (x["test_id"], x["line_number"], x["issue_severity"].lower(), x["issue_text"])
                    for x in data["results"]
                ]
            else:
                hits = []

                def walk(items):
                    for item in items:
                        if "error" in item:
                            raise ReviewError("Radon parse failed")
                        if item["type"] != "class" and item["complexity"] > 10:
                            hits.append(
                                (
                                    "CC",
                                    item["lineno"],
                                    "medium",
                                    f"Cyclomatic complexity {item['complexity']} (>10)",
                                )
                            )
                        walk(item.get("methods", []) + item.get("closures", []))

                for items in data.values():
                    walk(items)
            return "ok", hits
        except (ReviewError, ValueError, KeyError, TypeError, RecursionError):
            return "failed", []

    def scan(self, source):
        results = {}
        try:
            ast.parse(source)
            results["ast"] = ("ok", [])
        except SyntaxError as exc:
            results["ast"] = ("ok", [("syntax", exc.lineno or 1, "high", "Python syntax error")])
        except (ValueError, RecursionError, MemoryError):
            results["ast"] = ("failed", [])
        with tempfile.TemporaryDirectory(prefix="pr-review-skill-") as root:
            Path(root, "source.py").write_text(source, encoding="utf-8")
            commands = {
                "ruff": ["check", "--isolated", "--no-cache", "--output-format", "json", "source.py"],
                "bandit": ["-f", "json", "-ll", "--ignore-nosec", "source.py"],
                "radon": ["cc", "-j", "source.py"],
            }
            for tool, args in commands.items():
                results[tool] = self.analyzer(tool, args, root)
        return results


def line_map(before, after):
    old, new = before.splitlines(), after.splitlines()
    matcher = difflib.SequenceMatcher(None, old, new)
    added = set()
    for op, _, _, start, end in matcher.get_opcodes():
        if op in ("insert", "replace"):
            added.update(range(start + 1, end + 1))
    return old, new, added


def key(hit, lines):
    rule, line, _, message = hit
    evidence = lines[line - 1].strip() if 0 < line <= len(lines) else ""
    return rule, message, evidence


def introduced(base_scan, head_scan, old, new, added):
    findings = []
    coverage = {}
    for tool, (status, hits) in head_scan.items():
        base_status, old_hits = base_scan.get(tool, ("not_applicable", []))
        coverage[tool] = {"head": status, "base": base_status}
        if status != "ok" or base_status not in ("ok", "not_applicable"):
            continue
        baseline = collections.Counter(key(hit, old) for hit in old_hits)
        # Consume identical unchanged hits first, so a new duplicate is not hidden.
        for hit in sorted(hits, key=lambda value: value[1] in added):
            rule, line, severity, message = hit
            fingerprint = key(hit, new)
            if baseline[fingerprint]:
                baseline[fingerprint] -= 1
                continue
            if line not in added or not 0 < line <= len(new):
                continue
            findings.append(
                {
                    "tool": tool,
                    "rule": rule,
                    "line": line,
                    "severity": severity,
                    "message": message[:400],
                    "evidence": new[line - 1][:300],
                }
            )
    return findings, coverage


def collect(args):
    collector = Collector(args.repo, time.monotonic() + args.timeout, not args.no_tools)
    root = Path(os.fsdecode(collector.git("rev-parse", "--show-toplevel").rstrip(b"\n"))).resolve()
    if root != collector.repo:
        raise ReviewError("Specify the repository root")
    base_tip = collector.commit(args.base)
    head = collector.commit(args.head)
    base = collector.commit(collector.git("merge-base", base_tip, head).decode("ascii").strip())
    files = list(collector.changed(base, head))
    report = {
        "schema_version": 1,
        "base_tip": base_tip,
        "merge_base": base,
        "head": head,
        "scope": "Committed changes only; no checkout, network, test execution or write",
        "diff_method": "Source comparison; verify GitHub inline coordinates independently",
        "total_files": len(files),
        "omitted_files": max(0, len(files) - args.max_files),
        "files": [],
        "findings": [],
        "findings_truncated": False,
    }
    budget = MAX_TOTAL_PATCH
    for status, old_path, path in files[: args.max_files]:
        item = {"path": path, "old_path": old_path, "status": status}
        report["files"].append(item)
        if status == "D":
            item["coverage"] = "deleted; no head-side evidence"
            continue
        if any(SECRET_PATH.search(p) or GENERATED.search(p) for p in (path, old_path) if p):
            item["coverage"] = "excluded sensitive or generated path"
            continue
        try:
            before = collector.read_blob(base, old_path) if old_path else ""
            after = collector.read_blob(head, path)
            old, new, added = line_map(before, after)
            # No filenames in the synthesized patch headers; JSON contains paths separately.
            patch = "\n".join(difflib.unified_diff(old, new, fromfile="base", tofile="head", lineterm=""))
            if len(patch) > min(MAX_PATCH, budget):
                item["patch"] = ""
                item["coverage"] = "patch withheld; exceeds evidence budget"
            else:
                item["patch"] = patch
                budget -= len(patch)
                item["coverage"] = "reviewable diff"
            item["added_lines"] = sorted(added)
            if not path.lower().endswith(".py"):
                item["static_analysis"] = "unsupported language; agent review only"
                continue
            if not added:
                item["static_analysis"] = "no added or modified lines"
                continue
            base_scan = collector.scan(before) if old_path else {}
            head_scan = collector.scan(after)
            findings, item["analyzers"] = introduced(base_scan, head_scan, old, new, added)
            for hit in findings:
                if len(report["findings"]) >= MAX_FINDINGS:
                    report["findings_truncated"] = True
                    break
                report["findings"].append({"path": path, **hit})
        except ReviewError as exc:
            item["coverage"] = str(exc)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="Existing local repository")
    parser.add_argument("--base", required=True, help="Existing base branch or commit")
    parser.add_argument("--head", default="HEAD", help="Existing head branch or commit")
    parser.add_argument("--max-files", type=int, choices=range(1, MAX_FILES + 1), default=20, metavar="1-40")
    parser.add_argument("--timeout", type=int, choices=range(10, 121), default=90, metavar="10-120")
    parser.add_argument("--no-tools", action="store_true", help="Use only the built-in syntax check")
    args = parser.parse_args()
    try:
        print(json.dumps(collect(args), ensure_ascii=True, indent=2))
    except (ReviewError, ValueError, OSError, RecursionError):
        print(
            json.dumps(
                {
                    "error": "Cannot collect review evidence. Check the local repository, "
                    "commit refs, merge base, Git installation or time budget."
                }
            )
        )
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
