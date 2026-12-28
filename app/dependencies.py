"""Shared process-lifetime service clients."""

from app.github.auth import GitHubAppAuth
from app.github.client import GitHubClient
from app.llm.model import get_llm_client


def clients(settings, http):
    auth = GitHubAppAuth(settings.GITHUB_APP_ID, settings.GITHUB_PRIVATE_KEY.get_secret_value(), http)
    return GitHubClient(auth, http, settings.GITHUB_API_URL), get_llm_client(settings, http)
