"""GitHub REST client. Retries reads only; never blindly retries writes."""

import asyncio
import base64
from urllib.parse import quote

import httpx

from app.github.auth import GitHubAppAuth


class GitHubError(Exception):
    def __init__(self, status: int | None = None):
        self.status = status
        super().__init__("GitHub request failed")

    @property
    def transient(self):
        return self.status is None or self.status in (408, 429, 500, 502, 503, 504)


class GitHubClient:
    def __init__(self, auth: GitHubAppAuth, client: httpx.AsyncClient, api_url="https://api.github.com"):
        self.auth = auth
        self.client = client
        self.api_url = api_url.rstrip("/")

    async def request(self, method, path, *, installation_id, repository_id, **kwargs):
        for attempt in range(3 if method == "GET" else 1):
            try:
                token = await self.auth.get_installation_token(installation_id, self.api_url, repository_id)
                response = await self.client.request(
                    method,
                    self.api_url + path,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Accept": "application/vnd.github+json",
                        "X-GitHub-Api-Version": "2022-11-28",
                    },
                    **kwargs,
                )
            except httpx.HTTPError:
                if method == "GET" and attempt < 2:
                    await asyncio.sleep(0.5 * 2**attempt)
                    continue
                raise GitHubError() from None
            if response.is_success:
                return response.json()
            if method == "GET" and attempt < 2:
                if response.status_code == 401:
                    self.auth.clear(installation_id, repository_id)
                    continue
                if response.status_code in (429, 500, 502, 503, 504):
                    try:
                        delay = float(response.headers.get("Retry-After", 0.5 * 2**attempt))
                    except ValueError:
                        delay = 2
                    if delay <= 10:
                        await asyncio.sleep(max(0, delay))
                        continue
            raise GitHubError(response.status_code)
        raise GitHubError()

    @staticmethod
    def repo_path(owner, repo):
        return f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}"

    async def get_pull_request(self, owner, repo, pr_number, **auth):
        return await self.request("GET", self.repo_path(owner, repo) + f"/pulls/{pr_number}", **auth)

    async def get_pull_request_files(self, owner, repo, pr_number, *, limit=100, **auth):
        result = []
        for page in range(1, (limit // 100) + 2):
            batch = await self.request(
                "GET",
                self.repo_path(owner, repo) + f"/pulls/{pr_number}/files",
                params={"page": page, "per_page": 100},
                **auth,
            )
            result.extend(batch)
            if len(result) >= limit or len(batch) < 100:
                break
        return result[:limit]

    async def get_file_content(self, owner, repo, path, ref, *, max_bytes=100000, **auth):
        try:
            data = await self.request(
                "GET",
                self.repo_path(owner, repo) + "/contents/" + quote(path, safe="/"),
                params={"ref": ref},
                **auth,
            )
        except GitHubError as exc:
            if exc.status == 404:
                return None
            raise
        if (
            not isinstance(data, dict)
            or data.get("type") != "file"
            or data.get("encoding") != "base64"
            or data.get("size", max_bytes + 1) > max_bytes
        ):
            return None
        try:
            value = base64.b64decode(data["content"]).decode("utf-8")
            return value if len(value.encode()) <= max_bytes else None
        except (ValueError, KeyError, UnicodeError):
            return None

    async def create_review(self, owner, repo, pr_number, commit_id, body, event, comments=None, **auth):
        payload = {"commit_id": commit_id, "body": body, "event": event}
        if comments:
            payload["comments"] = comments
        return await self.request(
            "POST", self.repo_path(owner, repo) + f"/pulls/{pr_number}/reviews", json=payload, **auth
        )

    async def find_review(self, owner, repo, pr_number, marker, **auth):
        # A random persisted review marker makes reconciliation independent of content or model.
        for page in range(1, 21):
            reviews = await self.request(
                "GET",
                self.repo_path(owner, repo) + f"/pulls/{pr_number}/reviews",
                params={"page": page, "per_page": 100},
                **auth,
            )
            for review in reviews:
                if marker in (review.get("body") or "") and review.get("user", {}).get("type") == "Bot":
                    return review
            if len(reviews) < 100:
                return None
        raise GitHubError()
