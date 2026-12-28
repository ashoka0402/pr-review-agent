"""Typed, bounded tools used by the reviewer. Missing evidence is explicit."""

import asyncio
import hashlib
from importlib.metadata import version

from app.analysis.context import python_context, related_candidates, risk_signals
from app.github.diff_fetcher import DiffFetcher, excluded
from app.static_analysis.engine import StaticAnalyzer, deserialize, serialize


class ToolRegistry:
    def __init__(self, settings, github_client, store=None):
        self.settings = settings
        self.github_client = github_client
        self.diff_fetcher = DiffFetcher(github_client, settings)
        self.analyzer = StaticAnalyzer(settings)
        self.store = store
        self.limiter = asyncio.Semaphore(4)

    async def fetch_file(self, owner, repo, path, sha, **auth):
        if excluded(path):
            return None
        async with self.limiter:
            return await self.github_client.get_file_content(
                owner, repo, path, sha, max_bytes=self.settings.MAX_FILE_BYTES, **auth
            )

    async def fetch_changed(self, owner, repo, diff, **auth):
        async def fetch(f):
            if f.status == "removed" or not f.patch or excluded(f.filename):
                return f.filename, None, None
            head = await self.fetch_file(owner, repo, f.filename, diff.head_sha, **auth)
            base = None
            if f.status != "added":
                base = await self.fetch_file(
                    owner, repo, f.previous_filename or f.filename, diff.base_sha, **auth
                )
            return f.filename, head, base

        result = await asyncio.gather(*(fetch(f) for f in diff.file_changes))
        return ({p: h for p, h, _ in result if h is not None}, {p: b for p, _, b in result if b is not None})

    async def analyze_source(self, source, repository_id):
        # Include analysis config in the cache key. Cache only scanner results,
        # never source code, and namespace by repository.
        config = (
            self.settings.ENABLE_LINTING,
            self.settings.ENABLE_SECURITY_SCAN,
            self.settings.ENABLE_COMPLEXITY_ANALYSIS,
            self.settings.BANDIT_SEVERITY_LEVEL,
            self.settings.CYCLOMATIC_COMPLEXITY_THRESHOLD,
            self.settings.MAINTAINABILITY_INDEX_THRESHOLD,
        )
        engine_version = tuple(version(name) for name in ("ruff", "bandit", "radon"))
        key = hashlib.sha256((f"v3:{repository_id}:{config}:{engine_version}:" + source).encode()).hexdigest()
        if self.store:
            hit = await asyncio.to_thread(self.store.cache_get, key)
            if hit is not None:
                return deserialize(hit)
        async with self.limiter:
            results = await self.analyzer.analyze(source)
        if self.store and all(x.status in {"ok", "disabled"} for x in results.values()):
            await asyncio.to_thread(
                self.store.cache_put, key, serialize(results), self.settings.CACHE_MAX_ENTRIES
            )
        return results

    async def static_analysis(self, heads, bases, repository_id):
        async def one(path, source):
            head = await self.analyze_source(source, repository_id)
            base = await self.analyze_source(bases[path], repository_id) if path in bases else {}
            return path, (head, base)

        return dict(await asyncio.gather(*(one(p, s) for p, s in heads.items() if p.endswith(".py"))))

    async def related_context(self, owner, repo, diff, heads, **auth):
        paths = related_candidates(heads)[: self.settings.MAX_CONTEXT_FILES]
        # Fetch at immutable SHA; avoid reading files outside the installed repository.
        files = await asyncio.gather(*(self.fetch_file(owner, repo, p, diff.head_sha, **auth) for p in paths))
        return {p: s for p, s in zip(paths, files) if s is not None}

    def context(self, diff, heads):
        return {
            "risk_signals": risk_signals(diff, self.settings),
            "symbols": {p: python_context(p, s) for p, s in heads.items() if p.endswith(".py")},
        }
