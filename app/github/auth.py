"""Async GitHub App authentication with repository-scoped token caching."""

import asyncio
import time
from datetime import datetime, timedelta, timezone

import httpx
import jwt


class GitHubAppAuth:
    def __init__(self, app_id: str, private_key: str, client: httpx.AsyncClient):
        self.app_id = app_id
        self.private_key = private_key
        self.client = client
        self._tokens = {}
        self._lock = asyncio.Lock()

    def generate_jwt(self) -> str:
        now = int(time.time())
        return jwt.encode(
            {"iat": now - 60, "exp": now + 540, "iss": self.app_id},
            self.private_key,
            algorithm="RS256",
        )

    async def get_installation_token(self, installation_id: int, api_url: str, repository_id: int) -> str:
        key = (installation_id, repository_id)
        async with self._lock:
            current = self._tokens.get(key)
            if current and current[1] > datetime.now(timezone.utc) + timedelta(minutes=5):
                return current[0]
            response = await self.client.post(
                f"{api_url}/app/installations/{installation_id}/access_tokens",
                headers={
                    "Authorization": f"Bearer {self.generate_jwt()}",
                    "Accept": "application/vnd.github+json",
                },
                json={
                    "repository_ids": [repository_id],
                    "permissions": {"contents": "read", "pull_requests": "write"},
                },
            )
            response.raise_for_status()
            data = response.json()
            self._tokens = {k: v for k, v in self._tokens.items() if v[1] > datetime.now(timezone.utc)}
            if len(self._tokens) >= 1000:
                self._tokens.pop(next(iter(self._tokens)))
            self._tokens[key] = (
                data["token"],
                datetime.fromisoformat(data["expires_at"].replace("Z", "+00:00")),
            )
            return data["token"]

    def clear(self, installation_id: int, repository_id: int) -> None:
        self._tokens.pop((installation_id, repository_id), None)
