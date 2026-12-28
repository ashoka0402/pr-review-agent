"""Validate the configured GitHub App without printing tokens or secrets."""

import asyncio

import httpx

from app.config import settings
from app.github.auth import GitHubAppAuth


async def main():
    if not all(settings.readiness().values()):
        raise SystemExit("Configure GitHub and provider credentials in .env first")
    async with httpx.AsyncClient(timeout=15, follow_redirects=False) as client:
        auth = GitHubAppAuth(settings.GITHUB_APP_ID, settings.GITHUB_PRIVATE_KEY.get_secret_value(), client)
        try:
            response = await client.get(
                settings.GITHUB_API_URL.rstrip("/") + "/app",
                headers={
                    "Authorization": f"Bearer {auth.generate_jwt()}",
                    "Accept": "application/vnd.github+json",
                },
            )
            response.raise_for_status()
        except (httpx.HTTPError, ValueError):
            raise SystemExit("GitHub App authentication failed") from None
        print("GitHub App authentication succeeded")


if __name__ == "__main__":
    asyncio.run(main())
