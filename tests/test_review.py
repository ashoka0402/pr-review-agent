import asyncio
import hashlib
import hmac
import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app.agents.reviewer import PRReviewer, checked_evidence
from app.config import Settings
from app.github.diff_fetcher import DiffFetcher, FileChange, PRDiff, StaleReview, patch_lines
from app.llm.model import LLMError, OpenAIClient, Usage
from app.llm.schemas import Category, Finding, ModelReview, Severity
from app.main import create_app
from app.static_analysis.engine import StaticAnalyzer
from app.storage.jobs import JobStore, QueueFull
from app.worker import process_job

HEAD, BASE = "a" * 40, "b" * 40
DATA = dict(
    installation_id=1, repository_id=2, owner="owner", repo="repo", pr_number=3, head_sha=HEAD, base_sha=BASE
)
SOURCE = "def run(value):\n    return eval(value)\n"
PATCH = "@@ -0,0 +1,2 @@\n+def run(value):\n+    return eval(value)"
AUTH = dict(installation_id=1, repository_id=2)


def cfg(tmp_path, **kwargs):
    kwargs.setdefault("SELF_HOSTED_REPOSITORY_IDS", [2])
    return Settings(
        DATABASE_PATH=str(tmp_path / "review.db"),
        GITHUB_WEBHOOK_SECRET="unit-test-secret",
        AGENT_MAX_ITERATIONS=0,
        **kwargs,
    )


def delivery():
    return {
        "action": "opened",
        "installation": {"id": 1},
        "repository": {"id": 2, "name": "repo", "owner": {"login": "owner"}, "private": False},
        "pull_request": {"number": 3, "head": {"sha": HEAD}, "base": {"sha": BASE}},
    }


def post(client, data, delivery_id="delivery-1", secret="unit-test-secret"):
    body = json.dumps(data).encode()
    signature = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return client.post(
        "/webhooks/github",
        content=body,
        headers={
            "X-Hub-Signature-256": signature,
            "X-Github-Event": "pull_request",
            "X-Github-Delivery": delivery_id,
        },
    )


def test_webhook_durable_and_idempotent(tmp_path):
    settings = cfg(tmp_path)
    with TestClient(create_app(settings)) as client:
        one = post(client, delivery())
        assert one.status_code == 202 and one.json()["queued"]
        assert post(client, delivery()).json()["job_id"] == one.json()["job_id"]
        assert not post(client, delivery(), "another").json()["queued"]
        assert post(client, delivery(), secret="bad").status_code == 401
        assert client.get("/health/ready").status_code == 503
    assert JobStore(settings.DATABASE_PATH).status_counts() == {"queued": 1}


def test_webhook_limit_and_private(tmp_path):
    with TestClient(create_app(cfg(tmp_path, MAX_WEBHOOK_BYTES=1024))) as client:
        assert client.post("/webhooks/github", content=b"x" * 1025).status_code == 413
        data = delivery()
        data["repository"]["private"] = True
        assert post(client, data).json()["message"] == "Private repository review disabled"
        assert post(client, {"action": "opened"}).status_code == 400


def test_queue_recovery_and_budget(tmp_path):
    settings = cfg(tmp_path, LLM_MAX_CALLS=1)
    store = JobStore(settings.DATABASE_PATH)
    ident, created = store.enqueue("a", DATA, 1, 1)
    assert created
    with pytest.raises(QueueFull):
        store.enqueue("b", {**DATA, "head_sha": "c" * 40}, 1, 1)
    job = store.claim(30, 3)
    assert job.id == ident and store.claim(30, 3) is None
    assert store.reserve_inference(job, 100, 512, settings)
    assert not store.reserve_inference(job, 100, 512, settings)
    store.save_result(job, {"review": {}})
    store.begin_publish(job)
    with store.connect() as db:
        db.execute("UPDATE jobs SET lease_until=?", (time.time() - 1,))
    recovered = JobStore(settings.DATABASE_PATH).claim(30, 3)
    assert recovered.id == job.id and recovered.publish_started == 1 and recovered.lease != job.lease
    assert not store.reserve_inference(recovered, 100, 512, settings)
    with pytest.raises(RuntimeError):
        store.begin_publish(recovered)
    store.finish(recovered, "completed", review_id=4)
    assert store.status_counts() == {"completed": 1}


def test_patch_and_evidence():
    added, removed = patch_lines("@@ -5,2 +5,2 @@\n-old\n+new\n same")
    assert added == {5: "new"} and removed == {5: "old"}
    f = FileChange("a.py", "added", 1, 0, 1, added_lines={1: "new"}, complete=True)
    diff = PRDiff(1, BASE, HEAD, 1, 0, 1, 1, [f], "", "small")
    finding = Finding(
        category=Category.SECURITY,
        severity=Severity.HIGH,
        title="Bug",
        description="Issue",
        suggestion="Fix",
        file_path="a.py",
        line_number=1,
        evidence="new",
        confidence=0.9,
    )
    assert checked_evidence(finding, diff, {"a.py": "new\n"})
    assert not checked_evidence(finding.model_copy(update={"line_number": 2}), diff, {"a.py": "new\n"})
    assert not checked_evidence(finding, diff, {"a.py": "different\n"})


def test_real_static_analyzers(tmp_path):
    results = asyncio.run(StaticAnalyzer(cfg(tmp_path)).analyze(SOURCE))
    assert all(x.status == "ok" for x in results.values()), results
    assert any(x.rule == "B307" for x in results["security"].diagnostics)


def test_invalid_schema_and_budget(tmp_path):
    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(
                    200,
                    json={
                        "choices": [
                            {
                                "finish_reason": "stop",
                                "message": {
                                    "content": json.dumps({"summary": "broken", "recommendation": "APPROVE"})
                                },
                            }
                        ],
                        "usage": {"prompt_tokens": 4, "completion_tokens": 2},
                    },
                )
            )
        ) as client:
            llm = OpenAIClient(cfg(tmp_path, LLM_MAX_CALLS=1), client)
            usage = Usage()
            with pytest.raises(LLMError):
                await llm.generate_review("system", "user", usage)
            assert usage.calls == 1 and usage.input_tokens == 4
            with pytest.raises(LLMError):
                await llm.generate_review("system", "user", usage)

    asyncio.run(run())


class FakeGithub:
    def __init__(self, stale=False, fail_publish=False):
        self.stale = stale
        self.fail_publish = fail_publish
        self.posts = []
        self.lookups = 0

    async def get_pull_request(self, *args, **kwargs):
        return {
            "state": "open",
            "head": {"sha": "c" * 40 if self.stale else HEAD},
            "base": {"sha": BASE, "repo": {"private": False}},
            "changed_files": 1,
            "additions": 2,
            "deletions": 0,
            "title": "Change",
            "body": "details",
            "draft": False,
        }

    async def get_pull_request_files(self, *args, **kwargs):
        return [
            {
                "filename": "a.py",
                "status": "added",
                "additions": 2,
                "deletions": 0,
                "changes": 2,
                "patch": PATCH,
            }
        ]

    async def get_file_content(self, owner, repo, path, ref, **kwargs):
        return SOURCE if path == "a.py" and ref == HEAD else None

    async def find_review(self, *args, **kwargs):
        self.lookups += 1
        return {"id": 99} if self.posts else None

    async def create_review(self, *args, **kwargs):
        self.posts.append(kwargs)
        if self.fail_publish:
            raise TimeoutError()
        return {"id": 99}


class FakeModel:
    async def generate_review(self, system_prompt, user_prompt, usage, **kwargs):
        usage.calls += 1
        return ModelReview(
            summary="review",
            findings=[
                Finding(
                    category=Category.SECURITY,
                    severity=Severity.HIGH,
                    title="Potential issue",
                    description="Issue",
                    suggestion="Avoid dynamic evaluation",
                    file_path="a.py",
                    line_number=2,
                    evidence="return eval(value)",
                    confidence=0.95,
                ),
                Finding(
                    category=Category.SECURITY,
                    severity=Severity.CRITICAL,
                    title="Invented",
                    description="No evidence",
                    suggestion="Fix",
                    file_path="missing.py",
                    line_number=1,
                    evidence="nope",
                    confidence=1,
                ),
            ],
            uncertain_areas=[],
        )


class Archive:
    enabled = False


def test_full_worker_review_and_reconciliation(tmp_path):
    settings = cfg(tmp_path, AUTO_APPROVE=True)
    store = JobStore(settings.DATABASE_PATH)
    store.enqueue("a", DATA, 10, 10)
    github = FakeGithub(fail_publish=True)
    reviewer = PRReviewer(settings, github, FakeModel(), store)
    job = store.claim(30, 3)
    asyncio.run(process_job(job, store, reviewer, settings, Archive()))
    assert len(github.posts) == 1
    assert github.posts[0]["event"] == "COMMENT"
    assert github.posts[0]["comments"][0]["line"] == 2
    assert "Invented" not in github.posts[0]["body"]
    with store.connect() as db:
        db.execute("UPDATE jobs SET available_at=0")
    recovered = store.claim(30, 3)
    asyncio.run(process_job(recovered, store, reviewer, settings, Archive()))
    assert len(github.posts) == 1 and store.status_counts() == {"completed": 1}


def test_superseded_before_model(tmp_path):
    settings = cfg(tmp_path)
    store = JobStore(settings.DATABASE_PATH)
    store.enqueue("a", DATA, 10, 10)
    github = FakeGithub(stale=True)
    asyncio.run(
        process_job(
            store.claim(30, 3), store, PRReviewer(settings, github, FakeModel(), store), settings, Archive()
        )
    )
    assert store.status_counts() == {"superseded": 1}
    assert not github.posts


def test_partial_diff_never_approves(tmp_path):
    settings = cfg(tmp_path, AUTO_APPROVE=True)
    from app.review.scorer import decide

    assert decide(settings, [], [], False, 1, False).value == "COMMENT"


def test_stale_revision(tmp_path):
    with pytest.raises(StaleReview):
        asyncio.run(
            DiffFetcher(FakeGithub(stale=True), cfg(tmp_path)).fetch_pr_diff(
                "owner", "repo", 3, HEAD, BASE, **AUTH
            )
        )


def test_github_client_scoped_token_and_pagination(tmp_path):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    from app.github.auth import GitHubAppAuth
    from app.github.client import GitHubClient

    key = (
        rsa.generate_private_key(public_exponent=65537, key_size=2048)
        .private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
        .decode()
    )
    requests = []

    def handler(req):
        requests.append(req)
        if "/access_tokens" in req.url.path:
            payload = json.loads(req.content)
            assert payload["repository_ids"] == [2]
            assert payload["permissions"]["contents"] == "read"
            return httpx.Response(201, json={"token": "unit-token", "expires_at": "2099-01-01T01:00:00Z"})
        assert req.headers["authorization"] == "Bearer unit-token"
        if req.url.path.endswith("/files"):
            return httpx.Response(200, json=[{"filename": "a.py"}])
        if "/contents/" in req.url.path:
            import base64

            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "encoding": "base64",
                    "size": len(SOURCE),
                    "content": base64.b64encode(SOURCE.encode()).decode(),
                },
            )
        return httpx.Response(200, json={"state": "open"})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            github = GitHubClient(GitHubAppAuth("1", key, http), http)
            assert await github.get_pull_request("owner", "repo", 3, **AUTH) == {"state": "open"}
            assert await github.get_pull_request_files("owner", "repo", 3, **AUTH) == [{"filename": "a.py"}]
            assert await github.get_file_content("owner", "repo", "a.py", HEAD, **AUTH) == SOURCE

    asyncio.run(run())
    assert sum("/access_tokens" in req.url.path for req in requests) == 1


def test_missing_tools_not_success(tmp_path, monkeypatch):
    import shutil

    monkeypatch.setattr(shutil, "which", lambda _: None)
    results = asyncio.run(StaticAnalyzer(cfg(tmp_path)).analyze(SOURCE))
    assert all(x.status == "unavailable" for x in results.values())


def test_incomplete_patch_no_approval(tmp_path):
    class Incomplete(FakeGithub):
        async def get_pull_request_files(self, *args, **kwargs):
            return [
                {
                    "filename": "a.py",
                    "status": "added",
                    "additions": 2,
                    "deletions": 0,
                    "changes": 2,
                    "patch": "@@ -0,0 +1 @@\n+x=1",
                }
            ]

    diff = asyncio.run(
        DiffFetcher(Incomplete(), cfg(tmp_path)).fetch_pr_diff("owner", "repo", 3, HEAD, BASE, **AUTH)
    )
    assert not diff.complete and not diff.file_changes[0].complete


def test_redaction_and_policy(tmp_path):
    from app.analysis.redaction import redact
    from app.review.scorer import decide

    assert "unit-password" not in redact("password='unit-password'")
    settings = cfg(tmp_path, AUTO_APPROVE=True)
    assert decide(settings, [], [], True, 1, False).value == "APPROVE"
    assert decide(settings, [], [], True, 1, True).value == "COMMENT"
    assert decide(settings, [], ["verified"], True, 1, False).value == "REQUEST_CHANGES"


def test_hosted_app_no_default_shared_spend(tmp_path):
    settings = cfg(tmp_path, SELF_HOSTED_REPOSITORY_IDS=[])
    with TestClient(create_app(settings)) as client:
        response = post(client, delivery())
        assert response.status_code == 202
        assert "not enabled" in response.json()["message"]
    store = JobStore(settings.DATABASE_PATH)
    assert not store.status_counts()
    store.enqueue("old", DATA, 10, 10)
    github = FakeGithub()
    job = store.claim(30, 3)
    asyncio.run(process_job(job, store, PRReviewer(settings, github, FakeModel()), settings, Archive()))
    assert store.status_counts() == {"ignored": 1}
    assert not github.posts and not github.lookups
