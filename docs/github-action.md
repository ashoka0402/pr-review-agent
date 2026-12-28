# PR Review Agent — bring your own key (BYOK)

Run the same evidence-first hybrid review engine inside **your own repository's
GitHub Actions runner**. No GitHub App install, backend server, database, queue,
or account owned by the author is needed. This is the recommended public
distribution method. You supply the LLM key and pay your chosen provider.
GitHub bills any eligible Actions compute to your repository's account; ordinary
standard hosted runners on public repositories are free under GitHub's current
billing policy. Private repositories have plan-dependent included usage and
may incur charges.

## Three steps

1. In your repository, open Settings → Secrets and variables → Actions →
   New repository secret. Set `PR_REVIEW_LLM_KEY` to **your** provider API key.
   Never put the key in code, a workflow file, an issue or a PR comment.
2. Copy [the workflow example](../examples/pr-review.yml) to
   `.github/workflows/pr-review.yml` on the default branch. Set
   `llm-provider` to `anthropic` or `openai` and `llm-model` to a model ID your
   provider account can access. For production replace `@main` with the full
   reviewed commit SHA of this repository.
3. Open or update a non-draft PR between branches of your repository. The
   workflow retrieves the PR through the repository's temporary GitHub token,
   runs the analysis and writes an advisory review (summary and anchored findings).

You need Actions enabled and permission to create Actions workflows and
secrets, and the workflow token needs `contents: read` and
`pull-requests: write`. Organization policies may further restrict access.
If no key, token or model is supplied, the action fails before using any
provider. It never falls back to a maintainer key or a configured `.env`.
If model inference fails, the review reports incomplete coverage where possible.

## Security and cost boundaries

- The workflow runs from the trusted default branch using
  `pull_request_target`. It **never checks out or executes PR code**, package
  scripts, tests, build steps or project configuration. Only the action's
  pinned, trusted implementation and scanner dependencies run. The GitHub REST
  API supplies source and patches as data.
- Do not add PR checkout, PR-controlled commands, or untrusted artifacts to this
  privileged job. Review your default branch and action updates.
- Paid automatic reviews of forks are intentionally skipped. Drafts, stale
  revisions and unsupported events are skipped too. A private repository needs
  explicit `allow-private: "true"` after reviewing the model provider's data
  processing policy. The action is for github.com, not GitHub Enterprise Server.
- The runner uses one paid LLM call by default (maximum configurable to three),
  plus bounded source, context and output sizes. The provider's account
  determines actual charges. Set a provider-side budget and GitHub Actions
  spending limits; each new eligible revision can consume a new review.
- A stable revision marker skips an already published review. Concurrency
  cancels obsolete runs. This is best-effort deduplication, not a durable
  usage ledger; an aborted run after billing or an ambiguous write can still
  incur charges. The action posts COMMENT reviews only, without approving or
  blocking merges. It reports limitations, not guaranteed bug detection.
- No Agensi tool is invoked by this Action. For a no-separate-key agent-based
  workflow, use the [Agensi skill](agent-skill.md) in the user's connected host
  agent. Optional public documentation/advisory search there is paid by the
  user, with consent. The Action does not impersonate an Agensi buyer or
  attempt unattended paid calls.

## Existing GitHub App (self-host only)

The original webhook service remains available for users who deliberately
self-host. It now rejects repositories not explicitly allowed by the operator
(`SELF_HOSTED_REPOSITORY_IDS`, a JSON list of numeric repository IDs, default
empty). Both queue admission and the worker enforce this restriction.
A shared server still needs a provider account, server, gateway, durable disk,
and worker. Its credential is the operator's own and is **not** a public BYOK
service. Do not configure an author-owned key on a publicly shared service.

Repo changes do not automatically disable an older deployed server. If you
previously installed the GitHub App, uninstall it from repositories that switch
to this action to prevent duplicate reviews. The operator should stop the old
deployment or deploy the new fail-closed allowlist before sharing the App.

Official references:
[Actions billing](https://docs.github.com/en/actions/concepts/billing-and-usage),
[secure pull_request_target](https://docs.github.com/en/actions/reference/security/securely-using-pull_request_target),
[GitHub App versus Actions](https://docs.github.com/en/apps/creating-github-apps/about-creating-github-apps/deciding-when-to-build-a-github-app).
