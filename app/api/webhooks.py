"""Authenticates and durably enqueues webhook deliveries before acknowledgement."""

import asyncio
import hashlib
import hmac
import json
import re

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, ValidationError

from app.storage.jobs import QueueFull

router = APIRouter()
_NAME = r"^[A-Za-z0-9_.-]{1,100}$"
_SHA = r"^[a-fA-F0-9]{40}$"


class PullRequestJob(BaseModel):
    installation_id: int = Field(gt=0)
    repository_id: int = Field(gt=0)
    owner: str = Field(pattern=_NAME)
    repo: str = Field(pattern=_NAME)
    pr_number: int = Field(gt=0)
    head_sha: str = Field(pattern=_SHA)
    base_sha: str = Field(pattern=_SHA)


@router.post("/github", status_code=202)
async def github_webhook(request: Request):
    cfg = request.app.state.settings
    secret = cfg.GITHUB_WEBHOOK_SECRET.get_secret_value()
    if not secret:
        raise HTTPException(503, "Webhook not configured")
    signature = request.headers.get("x-hub-signature-256", "")
    digest = hmac.new(secret.encode(), digestmod=hashlib.sha256)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > cfg.MAX_WEBHOOK_BYTES:
            raise HTTPException(413, "Webhook too large")
        digest.update(chunk)
        body.extend(chunk)
    if not hmac.compare_digest("sha256=" + digest.hexdigest(), signature):
        raise HTTPException(401, "Invalid webhook signature")
    try:
        payload = json.loads(body)
        if not isinstance(payload, dict):
            raise ValueError()
    except (ValueError, UnicodeError):
        raise HTTPException(400, "Invalid webhook payload") from None
    event = request.headers.get("x-github-event")
    if event == "ping":
        return {"message": "pong"}
    if event != "pull_request" or payload.get("action") not in (
        "opened",
        "synchronize",
        "reopened",
        "ready_for_review",
    ):
        return {"message": "Ignored event"}
    delivery = request.headers.get("x-github-delivery", "")
    if not re.fullmatch(r"[A-Za-z0-9-]{1,100}", delivery):
        raise HTTPException(400, "Invalid delivery ID")
    try:
        pr, repo = payload["pull_request"], payload["repository"]
        # No private repository code is reviewed without explicit deployment consent.
        if repo.get("private") and not cfg.ALLOW_PRIVATE_REPOSITORIES:
            return {"message": "Private repository review disabled"}
        if pr.get("draft"):
            return {"message": "Draft pull request ignored"}
        data = PullRequestJob(
            installation_id=payload["installation"]["id"],
            repository_id=repo["id"],
            owner=repo["owner"]["login"],
            repo=repo["name"],
            pr_number=pr["number"],
            head_sha=pr["head"]["sha"],
            base_sha=pr["base"]["sha"],
        ).model_dump()
        if data["repository_id"] not in cfg.SELF_HOSTED_REPOSITORY_IDS:
            return {"message": "Repository not enabled for self-hosted review; use the BYOK Action"}
    except (ValidationError, KeyError, TypeError, AttributeError):
        raise HTTPException(400, "Malformed pull request event") from None
    try:
        job_id, created = await asyncio.to_thread(
            request.app.state.store.enqueue, delivery, data, cfg.MAX_QUEUED_JOBS, cfg.MAX_INSTALLATION_JOBS
        )
    except QueueFull:
        raise HTTPException(503, "Review queue is full", headers={"Retry-After": "30"}) from None
    return {"job_id": job_id, "queued": created}
