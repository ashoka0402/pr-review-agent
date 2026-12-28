"""Commit-anchored review publishing with safe line mapping and reconciliation."""

from app.review.formatter import format_inline_comment, format_review_summary


class ReviewPublisher:
    def __init__(self, github_client, diff_fetcher):
        self.github_client = github_client
        self.diff_fetcher = diff_fetcher

    async def publish(self, job, result, review, diff, *, before_write):
        auth = {"installation_id": job.installation_id, "repository_id": job.repository_id}
        args = (job.owner, job.repo, job.pr_number)
        marker = f"<!-- pr-review-agent:{job.id} -->"
        # Reconcile before writing; a timed-out POST is never blindly replayed.
        existing = await self.github_client.find_review(*args, marker, **auth)
        if existing is not None:
            return existing
        await self.diff_fetcher.current(*args, job.head_sha, job.base_sha, **auth)
        allowed = {f.filename: f.added_lines for f in diff.file_changes if f.complete}
        comments = []
        for f in review.findings:
            if f.line_number in allowed.get(f.file_path, {}):
                comments.append(
                    {
                        "path": f.file_path,
                        "line": f.line_number,
                        "side": "RIGHT",
                        "body": format_inline_comment(f),
                    }
                )
        # Persist intent before POST. If the process dies or response is ambiguous,
        # only reconciliation is allowed on subsequent attempts.
        await before_write()
        return await self.github_client.create_review(
            *args,
            commit_id=job.head_sha,
            body=format_review_summary(review, result) + "\n\n" + marker,
            event=review.recommendation.value,
            comments=comments[:30],
            **auth,
        )
