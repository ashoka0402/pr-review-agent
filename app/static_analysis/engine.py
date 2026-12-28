"""Isolated, bounded Python analysis. Never imports or executes submitted code."""

import asyncio
import json
import os
import shutil
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

from app.config import Settings


@dataclass
class Diagnostic:
    tool: str
    rule: str
    line: int
    severity: str
    message: str
    symbol: str = ""
    value: float = 0
    confidence: str = ""


@dataclass
class Analysis:
    status: str
    diagnostics: list[Diagnostic]


class StaticAnalyzer:
    def __init__(self, settings: Settings):
        self.settings = settings

    async def _run(self, executable, args, root):
        resolved = shutil.which(executable)
        if not resolved:
            return None
        # No inherited credentials, PYTHONPATH, or repository configuration.
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": root,
            "LC_ALL": "C.UTF-8",
            "PYTHONNOUSERSITE": "1",
        }
        proc = await asyncio.create_subprocess_exec(
            resolved,
            *args,
            cwd=root,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(), self.settings.ANALYZER_TIMEOUT_SECONDS)
        except (TimeoutError, asyncio.CancelledError):
            if proc.returncode is None:
                proc.kill()
            await proc.wait()
            raise
        if proc.returncode not in (0, 1) or len(stdout) > 2_000_000:
            raise ValueError("Analyzer failed")
        return json.loads(stdout)

    async def analyze(self, source: str) -> dict[str, Analysis]:
        async def run_one(name, enabled, executable, args, parse, root):
            if not enabled:
                return name, Analysis("disabled", [])
            try:
                data = await self._run(executable, args, root)
                if data is None:
                    return name, Analysis("unavailable", [])
                return name, Analysis("ok", parse(data))
            except (OSError, ValueError, KeyError, TypeError, TimeoutError):
                return name, Analysis("failed", [])

        # Files are written by content, under a constant name in a fresh directory.
        # No user-controlled paths or plugins are used.
        with tempfile.TemporaryDirectory(prefix="pr-review-") as root:
            Path(root, "source.py").write_text(source, encoding="utf-8")
            bandit_level = {"LOW": "-l", "MEDIUM": "-ll", "HIGH": "-lll"}[self.settings.BANDIT_SEVERITY_LEVEL]
            results = await asyncio.gather(
                run_one(
                    "linting",
                    self.settings.ENABLE_LINTING,
                    "ruff",
                    ["check", "--isolated", "--no-cache", "--output-format", "json", "source.py"],
                    self._ruff,
                    root,
                ),
                run_one(
                    "security",
                    self.settings.ENABLE_SECURITY_SCAN,
                    "bandit",
                    ["-f", "json", bandit_level, "source.py"],
                    self._bandit,
                    root,
                ),
                run_one(
                    "complexity",
                    self.settings.ENABLE_COMPLEXITY_ANALYSIS,
                    "radon",
                    ["cc", "-j", "source.py"],
                    self._radon,
                    root,
                ),
                run_one(
                    "maintainability",
                    self.settings.ENABLE_COMPLEXITY_ANALYSIS,
                    "radon",
                    ["mi", "-j", "source.py"],
                    self._maintainability,
                    root,
                ),
            )
            return dict(results)

    @staticmethod
    def _ruff(data):
        return [
            Diagnostic(
                "ruff",
                x["code"],
                x["location"]["row"],
                "high" if x["code"] in ("F821", "E999") else "low",
                x["message"],
            )
            for x in data
        ]

    @staticmethod
    def _bandit(data):
        if data.get("errors"):
            raise ValueError("Bandit reported scan errors")
        return [
            Diagnostic(
                "bandit",
                x["test_id"],
                x["line_number"],
                x["issue_severity"].lower(),
                x["issue_text"],
                confidence=x.get("issue_confidence", ""),
            )
            for x in data["results"]
        ]

    def _radon(self, data):
        result = []

        def walk(items, prefix=""):
            for item in items:
                if "error" in item:
                    raise ValueError("Radon could not parse file")
                name = prefix + item["name"]
                value = item["complexity"]
                if item.get("type") != "class" and value > self.settings.CYCLOMATIC_COMPLEXITY_THRESHOLD:
                    result.append(
                        Diagnostic(
                            "radon",
                            "CC",
                            item["lineno"],
                            "medium",
                            f"Cyclomatic complexity {value}",
                            name,
                            value,
                        )
                    )
                walk(item.get("methods", []) + item.get("closures", []), name + ".")

        for entries in data.values():
            if not isinstance(entries, list):
                raise ValueError("Radon could not parse file")
            walk(entries)
        return result

    def _maintainability(self, data):
        value = next(iter(data.values()))["mi"]
        return (
            [Diagnostic("radon", "MI", 1, "low", f"Maintainability index {value:.1f}", value=value)]
            if value < self.settings.MAINTAINABILITY_INDEX_THRESHOLD
            else []
        )


def serialize(results):
    return {
        key: {"status": val.status, "diagnostics": [asdict(d) for d in val.diagnostics]}
        for key, val in results.items()
    }


def deserialize(results):
    return {
        key: Analysis(val["status"], [Diagnostic(**d) for d in val["diagnostics"]])
        for key, val in results.items()
    }
