"""GitHub Action entry point: no app installation, server, database or shared LLM key."""

import asyncio
import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from pydantic import ValidationError

from app.agents.reviewer import PrivateRepositoryDisabled, PRReviewer
from app.api.webhooks import PullRequestJob
from app.config import Settings
from app.github.client import GitHubClient, GitHubError
from app.github.diff_fetcher import StaleReview
from app.llm.model import get_llm_client
from app.llm.schemas import ReviewRecommendation
from app.storage.jobs import Job

EVENTS = {"opened", "synchronize", "reopened", "ready_for_review"}


class ActionError(Exception):
    """Only fixed, non-secret error messages are emitted."""


@dataclass
class RepositoryToken:
    token: str = field(repr=False)
    repository_id: int

    async def get_installation_token(self, installation_id, api_url, repository_id):
        if repository_id != self.repository_id or api_url != "https://api.github.com":
            raise ActionError("Token scope mismatch")
        return self.token

    def clear(self, installation_id, repository_id):
        # Actions tokens cannot be refreshed by this process.
        pass


def action_settings(env):
    provider = env.get("REVIEW_LLM_PROVIDER", "")
    model = env.get("REVIEW_LLM_MODEL", "").strip()
    key = env.get("REVIEW_LLM_API_KEY", "").strip()
    token = env.get("REVIEW_GITHUB_TOKEN", "").strip()
    if provider not in ("anthropic", "openai") or not model or not key or not token:
        raise ActionError("Set provider, model, repository-owned LLM secret and GitHub token")
    try:
        calls = int(env.get("REVIEW_MAX_MODEL_CALLS", "1"))
        if not 1 <= calls <= 3:
            raise ValueError
    except ValueError:
        raise ActionError("max-model-calls must be between 1 and 3") from None
    private = env.get("REVIEW_ALLOW_PRIVATE", "false").lower()
    if private not in ("true", "false"):
        raise ActionError("allow-private must be true or false")
    # No .env or generic provider-key fallback, even if present in the runner.
    cfg = Settings(
        _env_file=None,
        GITHUB_API_URL="https://api.github.com",
        GITHUB_APP_ID="",
        GITHUB_PRIVATE_KEY="",
        GITHUB_WEBHOOK_SECRET="",
        LLM_PROVIDER=provider,
        LLM_MODEL=model,
        LLM_ROUTINE_MODEL="",
        ANTHROPIC_API_KEY=key if provider == "anthropic" else "",
        OPENAI_API_KEY=key if provider == "openai" else "",
        LLM_MAX_CALLS=calls,
        LLM_MAX_TOKENS=4096,
        LLM_MAX_INPUT_BYTES=60000,
        LLM_MAX_INPUT_TOKENS_PER_JOB=180000,
        LLM_MAX_OUTPUT_TOKENS_PER_JOB=calls * 4096,
        AGENT_MAX_ITERATIONS=calls - 1,
        AUTO_APPROVE=False,
        ALLOW_PRIVATE_REPOSITORIES=private == "true",
        S3_ENABLED=False,
    )
    return cfg, token


def event_job(env, payload, cfg):
    if env.get("GITHUB_EVENT_NAME") != "pull_request_target":
        raise ActionError("Use the trusted-base pull_request_target workflow; never run PR code")
    if not isinstance(payload, dict):
        raise ActionError("Invalid GitHub event")
    if payload.get("action") not in EVENTS:
        return None
    try:
        pr, repo = payload["pull_request"], payload["repository"]
        if pr.get("draft") or pr.get("state") != "open":
            return None
        if repo.get("private") and not cfg.ALLOW_PRIVATE_REPOSITORIES:
            raise ActionError("Private review requires explicit allow-private consent")
        if pr["base"]["repo"]["id"] != repo["id"]:
            raise ActionError("Base repository mismatch")
        # No automated paid inference on outside fork events.
        if (pr["head"].get("repo") or {}).get("id") != repo["id"]:
            return None
        if repo["full_name"].lower() != env.get("GITHUB_REPOSITORY", "").lower():
            raise ActionError("Repository mismatch")
        data = PullRequestJob(
            installation_id=1,  # only used by the scoped token adapter
            repository_id=repo["id"],
            owner=repo["owner"]["login"],
            repo=repo["name"],
            pr_number=pr["number"],
            head_sha=pr["head"]["sha"],
            base_sha=pr["base"]["sha"],
        ).model_dump()
    except (KeyError, TypeError, ValidationError, AttributeError):
        raise ActionError("Malformed GitHub event") from None
    key = f"{data['repository_id']}:{data['pr_number']}:{data['head_sha']}:{data['base_sha']}"
    identifier = "action-" + hashlib.sha256(key.encode()).hexdigest()[:32]
    return Job(
        id=identifier,
        **data,
        status="running",
        attempts=1,
        lease=None,
        publish_started=0,
        result=None,
    )


async def run(env):
    cfg, token = action_settings(env)
    try:
        event_file = Path(env["GITHUB_EVENT_PATH"])
        if event_file.stat().st_size > cfg.MAX_WEBHOOK_BYTES:
            raise ActionError("Event size limit exceeded")
        payload = json.loads(event_file.read_text(encoding="utf-8"))
    except (OSError, KeyError, ValueError):
        raise ActionError("Cannot read the GitHub event") from None
    job = event_job(env, payload, cfg)
    if job is None:
        print("PR Review Agent: skipped draft, fork or unsupported event")
        return
    auth = {"installation_id": job.installation_id, "repository_id": job.repository_id}
    args = (job.owner, job.repo, job.pr_number)
    marker = f"<!-- pr-review-agent:{job.id} -->"
    async with (
        asyncio.timeout(cfg.REVIEW_TIMEOUT_SECONDS),
        httpx.AsyncClient(
            timeout=httpx.Timeout(30, connect=8), follow_redirects=False, trust_env=False
        ) as client,
    ):
        github = GitHubClient(RepositoryToken(token, job.repository_id), client)
        if await github.find_review(*args, marker, **auth):
            print("PR Review Agent: this revision was already reviewed")
            return
        reviewer = PRReviewer(cfg, github, get_llm_client(cfg, client))
        result, review, diff = await reviewer.review_pr(job)
        # Advisory only; do not approve/block merges on behalf of Actions.
        review.recommendation = ReviewRecommendation.COMMENT
        result["review"] = review.model_dump(mode="json")

        async def before_write():
            # No durable server-side state. A subsequent run checks the stable marker.
            pass

        await reviewer.publisher.publish(job, result, review, diff, before_write=before_write)
        print("PR Review Agent: review posted; see the pull request for coverage and model usage")


def main():
    try:
        asyncio.run(run(os.environ))
    except StaleReview:
        print("PR Review Agent: revision changed, skipping stale review")
        return 0
    except PrivateRepositoryDisabled:
        print("PR Review Agent: private repository review disabled")
        return 1
    except ActionError as exc:
        print(f"PR Review Agent: {exc}")
        return 1
    except (GitHubError, httpx.HTTPError, TimeoutError, ValidationError, ValueError, OSError):
        print("PR Review Agent: review failed; check permissions, provider configuration and run status")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
