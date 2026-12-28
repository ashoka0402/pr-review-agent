"""Evidence-based coverage score, deliberately not a calibrated probability."""

from dataclasses import dataclass


@dataclass
class ConfidenceEvaluation:
    overall_score: float
    level: str


class ConfidenceEvaluator:
    def evaluate(
        self,
        *,
        files_total,
        files_reviewed,
        tools_expected,
        tools_ok,
        valid_findings,
        rejected_findings,
        unresolved,
        model_ok,
    ):
        coverage = files_reviewed / max(files_total, 1)
        tool_coverage = tools_ok / max(tools_expected, 1)
        evidence = valid_findings / max(valid_findings + rejected_findings, 1)
        if valid_findings == rejected_findings == 0:
            evidence = 1.0 if model_ok else 0.0
        score = 0.5 * coverage + 0.25 * tool_coverage + 0.25 * evidence
        if unresolved or not model_ok:
            score = min(score, 0.6)
        score = round(max(0.0, min(score, 1.0)), 3)
        return ConfidenceEvaluation(score, "high" if score >= 0.85 else "medium" if score >= 0.65 else "low")
