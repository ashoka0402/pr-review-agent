import asyncio
import json

import pytest

from app import action_review
from app.action_review import ActionError, RepositoryToken, action_settings, event_job


def env(**overrides):
    return {
        "REVIEW_LLM_PROVIDER": "anthropic",
        "REVIEW_LLM_MODEL": "test-model",
        "REVIEW_LLM_API_KEY": "test-" + "user-key",
        "REVIEW_GITHUB_TOKEN": "test-" + "repo-token",
        "GITHUB_EVENT_NAME": "pull_request_target",
        "GITHUB_REPOSITORY": "owner/repo",
        **overrides,
    }


def payload():
    return {
        "action": "opened",
        "repository": {"id": 2, "full_name": "owner/repo", "name": "repo", "owner": {"login": "owner"}},
        "pull_request": {
            "number": 3,
            "state": "open",
            "draft": False,
            "head": {"sha": "a" * 40, "repo": {"id": 2}},
            "base": {"sha": "b" * 40, "repo": {"id": 2}},
        },
    }


def test_byok_has_no_fallback(monkeypatch, tmp_path):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "host-key-not-allowed")
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("OPENAI_API_KEY=host-key-not-allowed")
    with pytest.raises(ActionError):
        action_settings(env(REVIEW_LLM_API_KEY=""))
    cfg, token = action_settings(env(REVIEW_LLM_PROVIDER="openai"))
    assert cfg.ANTHROPIC_API_KEY.get_secret_value() == ""
    assert cfg.OPENAI_API_KEY.get_secret_value() == env()["REVIEW_LLM_API_KEY"]
    assert token == env()["REVIEW_GITHUB_TOKEN"]
    assert cfg.LLM_MAX_CALLS == 1 and not cfg.AUTO_APPROVE
    with pytest.raises(ActionError):
        action_settings(env(REVIEW_MAX_MODEL_CALLS="4"))


def test_event_scope_and_consent():
    cfg, _ = action_settings(env())
    data = payload()
    job = event_job(env(), data, cfg)
    assert job.id == event_job(env(), data, cfg).id
    assert job.repository_id == 2
    assert job.id.startswith("action-")
    with pytest.raises(ActionError):
        event_job(env(GITHUB_EVENT_NAME="pull_request"), data, cfg)
    with pytest.raises(ActionError):
        event_job(env(GITHUB_REPOSITORY="someone/else"), data, cfg)
    data["pull_request"]["head"]["repo"]["id"] = 3
    assert event_job(env(), data, cfg) is None
    data["pull_request"]["head"]["repo"]["id"] = 2
    data["repository"]["private"] = True
    with pytest.raises(ActionError):
        event_job(env(), data, cfg)
    private, _ = action_settings(env(REVIEW_ALLOW_PRIVATE="true"))
    assert event_job(env(), data, private)


def test_token_scope():
    scoped = RepositoryToken("example", 2)
    assert asyncio.run(scoped.get_installation_token(1, "https://api.github.com", 2)) == "example"
    with pytest.raises(ActionError):
        asyncio.run(scoped.get_installation_token(1, "https://api.github.com", 3))
    with pytest.raises(ActionError):
        asyncio.run(scoped.get_installation_token(1, "https://example.com", 2))


def test_existing_review_avoids_paid_call(monkeypatch, tmp_path):
    path = tmp_path / "event.json"
    path.write_text(json.dumps(payload()))

    class Existing:
        def __init__(self, auth, client):
            assert auth.repository_id == 2

        async def find_review(self, *args, **kwargs):
            return {"id": 1}

    def fail(*args, **kwargs):
        pytest.fail("The model must not run when the revision was already reviewed")

    monkeypatch.setattr(action_review, "GitHubClient", Existing)
    monkeypatch.setattr(action_review, "get_llm_client", fail)
    asyncio.run(action_review.run(env(GITHUB_EVENT_PATH=str(path))))


def test_fork_never_calls_network(monkeypatch, tmp_path):
    data = payload()
    data["pull_request"]["head"]["repo"]["id"] = 3
    path = tmp_path / "event.json"
    path.write_text(json.dumps(data))

    def fail(*args, **kwargs):
        pytest.fail("A fork event must never contact the provider")

    monkeypatch.setattr(action_review.httpx, "AsyncClient", fail)
    asyncio.run(action_review.run(env(GITHUB_EVENT_PATH=str(path))))


def test_action_posts_with_users_credentials(monkeypatch, tmp_path):
    import base64

    import httpx

    event = tmp_path / "event.json"
    event.write_text(json.dumps(payload()))
    source = "def run(value):\n    return eval(value)\n"
    posts = []
    calls = []

    def handler(request):
        if request.url.host == "api.anthropic.com":
            assert request.headers["x-api-key"] == env()["REVIEW_LLM_API_KEY"]
            assert request.url.path == "/v1/messages"
            calls.append(request)
            return httpx.Response(
                200,
                json={
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {"summary": "Reviewed", "findings": [], "uncertain_areas": []}
                            ),
                        }
                    ],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 100, "output_tokens": 20},
                },
            )
        assert request.url.host == "api.github.com"
        assert request.headers["Authorization"] == "Bearer " + env()["REVIEW_GITHUB_TOKEN"]
        if request.url.path.endswith("/reviews"):
            if request.method == "POST":
                posts.append(json.loads(request.content))
                return httpx.Response(201, json={"id": 1})
            return httpx.Response(200, json=[])
        if request.url.path.endswith("/pulls/3"):
            pr = payload()["pull_request"]
            return httpx.Response(200, json={**pr, "changed_files": 1, "additions": 2, "deletions": 0})
        if request.url.path.endswith("/files"):
            return httpx.Response(
                200,
                json=[
                    {
                        "filename": "a.py",
                        "status": "added",
                        "additions": 2,
                        "deletions": 0,
                        "changes": 2,
                        "patch": "@@ -0,0 +1,2 @@\n+def run(value):\n+    return eval(value)",
                    }
                ],
            )
        if request.url.path.endswith("/contents/a.py"):
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "encoding": "base64",
                    "size": len(source),
                    "content": base64.b64encode(source.encode()).decode(),
                },
            )
        raise AssertionError("Unexpected test endpoint")

    client_class = httpx.AsyncClient
    monkeypatch.setattr(
        action_review.httpx,
        "AsyncClient",
        lambda **kwargs: client_class(transport=httpx.MockTransport(handler), **kwargs),
    )
    asyncio.run(action_review.run(env(GITHUB_EVENT_PATH=str(event))))
    assert len(calls) == len(posts) == 1
    assert posts[0]["commit_id"] == "a" * 40
    assert posts[0]["event"] == "COMMENT"
    assert "pr-review-agent:action-" in posts[0]["body"]
