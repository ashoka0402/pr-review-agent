"""Render bounded and sanitized review content."""

import html
import re

from app.analysis.redaction import redact


def safe(text):
    text = html.escape(redact(str(text))).replace("@", "@\u200b")
    text = re.sub(r"([\\\[\]()*_`~#!|])", r"\\\1", text)
    return text


def format_review_summary(review, result=None):
    result = result or {}
    parts = [
        "## PR Review Agent",
        f"**Risk:** {review.risk_score:g}/10 · **Decision:** {review.recommendation.value}",
        f"**Evidence coverage score:** {result.get('confidence', 0):.0%} (heuristic, not calibrated probability)",
        f"**Coverage:** {result.get('coverage', 'Unknown')}",
        "",
        safe(review.summary),
    ]
    if result.get("omissions"):
        parts += ["", "### Analysis limitations"] + [f"- {safe(x)}" for x in result["omissions"][:20]]
    if review.uncertain_areas:
        parts += ["", "### Unresolved questions"] + [f"- {safe(x)}" for x in review.uncertain_areas[:10]]
    parts += ["", "### Findings"]
    if not review.findings:
        parts.append(
            "No verified, newly introduced findings in the reviewed scope. This is not proof of correctness."
        )
    for f in review.findings[:30]:
        parts.append(
            f"- **{f.severity.value.upper()}** · {safe(f.title)} — {safe(f.file_path)}:{f.line_number}\n  {safe(f.description)}"
        )
    return "\n".join(parts)[:50000]


def format_inline_comment(f):
    return f"**{f.severity.value.upper()} — {safe(f.title)}**\n\n{safe(f.description)}\n\nSuggestion: {safe(f.suggestion)}"[
        :3500
    ]
