"""Deterministic final policy; the model cannot approve or block directly."""

from app.llm.schemas import ReviewRecommendation, Severity


def calculate_risk_score(findings, signals, complete):
    weights = {
        Severity.CRITICAL: 8,
        Severity.HIGH: 5,
        Severity.MEDIUM: 2,
        Severity.LOW: 0.5,
        Severity.INFO: 0.1,
    }
    return round(
        min(
            10,
            sum(weights[f.severity] for f in findings)
            + min(2, len(signals) * 0.25)
            + (1.5 if not complete else 0),
        ),
        1,
    )


def decide(settings, findings, verified_blockers, complete, confidence, draft):
    if draft:
        return ReviewRecommendation.COMMENT
    if verified_blockers:
        return ReviewRecommendation.REQUEST_CHANGES
    if (
        settings.AUTO_APPROVE
        and complete
        and not findings
        and confidence >= settings.AGENT_CONFIDENCE_THRESHOLD
    ):
        return ReviewRecommendation.APPROVE
    return ReviewRecommendation.COMMENT
