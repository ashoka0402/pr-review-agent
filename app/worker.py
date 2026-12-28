"""Durable review worker with bounded concurrency and safe write reconciliation."""

import asyncio
import logging
import signal
import uuid

import httpx

from app.agents.reviewer import PrivateRepositoryDisabled, PRReviewer
from app.config import settings as default_settings
from app.dependencies import clients
from app.github.client import GitHubError
from app.github.diff_fetcher import StaleReview
from app.observability.logging import setup_logging
from app.storage.jobs import JobStore
from app.storage.s3 import S3Client

logger = logging.getLogger(__name__)


async def process_job(job, store, reviewer, settings, archive):
    async def finish(status, **kwargs):
        await asyncio.to_thread(store.finish, job, status, **kwargs)
        logger.info("review job %s: %s", job.id, status)

    publication_started = bool(job.publish_started)

    async def before_write():
        nonlocal publication_started
        await asyncio.to_thread(store.begin_publish, job)
        publication_started = True

    try:
        # Also stop jobs queued before the allowlist was changed. Reconcile old writes only.
        if not job.publish_started and job.repository_id not in settings.SELF_HOSTED_REPOSITORY_IDS:
            await finish("ignored", error="repository_not_enabled")
            return
        async with asyncio.timeout(settings.REVIEW_TIMEOUT_SECONDS):
            if job.publish_started:
                auth = {"installation_id": job.installation_id, "repository_id": job.repository_id}
                found = await reviewer.publisher.github_client.find_review(
                    job.owner, job.repo, job.pr_number, f"<!-- pr-review-agent:{job.id} -->", **auth
                )
                if found:
                    await finish("completed", review_id=found["id"])
                elif job.attempts < settings.MAX_JOB_ATTEMPTS:
                    await finish("queued", error="publication_reconciliation", retry_delay=2**job.attempts)
                else:
                    await finish("publish_unknown", error="publication_unconfirmed")
                return
            result, review, diff = await reviewer.review_pr(job)
            await asyncio.to_thread(store.save_result, job, result)
            published = await reviewer.publisher.publish(job, result, review, diff, before_write=before_write)
            await finish("completed", review_id=published["id"])
            if archive.enabled:
                try:
                    await archive.upload_review(job, result)
                except Exception:
                    logger.warning("Optional archive failed for job %s", job.id)
    except StaleReview:
        await finish("superseded")
    except PrivateRepositoryDisabled:
        await finish("ignored", error="private_repository_disabled")
    except asyncio.CancelledError:
        # Unacknowledged work is recovered via its lease. Never retry a cancelled POST directly.
        raise
    except Exception as exc:
        if publication_started:
            # Explicit 4xx responses other than throttling are known rejected writes.
            if isinstance(exc, GitHubError) and exc.status in (400, 401, 403, 404, 422):
                await finish("failed", error="publication_rejected")
            elif job.attempts < settings.MAX_JOB_ATTEMPTS:
                await finish("queued", error="publication_reconciliation", retry_delay=2**job.attempts)
            else:
                await finish("publish_unknown", error="publication_unconfirmed")
        elif (
            isinstance(exc, TimeoutError) or isinstance(exc, GitHubError) and exc.transient
        ) and job.attempts < settings.MAX_JOB_ATTEMPTS:
            await finish("queued", error=type(exc).__name__, retry_delay=2**job.attempts)
        else:
            await finish("failed", error=type(exc).__name__)


async def run_worker(settings=default_settings):
    setup_logging(settings)
    if not all(settings.readiness().values()):
        raise RuntimeError("Required GitHub, LLM configuration or self-hosted allowlist missing")
    store = await asyncio.to_thread(JobStore, settings.DATABASE_PATH)
    archive = S3Client(settings)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass
    worker_id = uuid.uuid4().hex
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(30, connect=8),
        limits=httpx.Limits(max_connections=20),
        follow_redirects=False,
        trust_env=False,
    ) as http:
        github, llm = clients(settings, http)

        async def heartbeat():
            while not stop.is_set():
                await asyncio.to_thread(store.heartbeat, worker_id)
                try:
                    await asyncio.wait_for(stop.wait(), 5)
                except TimeoutError:
                    pass

        async def consume():
            while not stop.is_set():
                job = await asyncio.to_thread(
                    store.claim, settings.REVIEW_TIMEOUT_SECONDS, settings.MAX_JOB_ATTEMPTS
                )
                if job:
                    reviewer = PRReviewer(settings, github, llm, store)
                    await process_job(job, store, reviewer, settings, archive)
                else:
                    try:
                        await asyncio.wait_for(stop.wait(), 1)
                    except TimeoutError:
                        pass

        await asyncio.gather(heartbeat(), *(consume() for _ in range(settings.WORKER_CONCURRENCY)))


if __name__ == "__main__":
    asyncio.run(run_worker())
