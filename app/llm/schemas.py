"""Single validated review schema for both providers and application logic."""

from enum import Enum

from pydantic import BaseModel, ConfigDict, Field


class ReviewRecommendation(str, Enum):
    APPROVE = "APPROVE"
    REQUEST_CHANGES = "REQUEST_CHANGES"
    COMMENT = "COMMENT"


class Category(str, Enum):
    SECURITY = "Security"
    CODE_QUALITY = "Code Quality"
    PERFORMANCE = "Performance"
    BEST_PRACTICE = "Best Practice"
    TESTING = "Testing"
    DOCUMENTATION = "Documentation"
    STYLE = "Style"


class Severity(str, Enum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    INFO = "info"


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    category: Category
    severity: Severity
    title: str = Field(min_length=1, max_length=150)
    description: str = Field(min_length=1, max_length=1200)
    suggestion: str = Field(max_length=1200)
    file_path: str = Field(min_length=1, max_length=1000)
    line_number: int = Field(ge=1)
    evidence: str = Field(min_length=1, max_length=500)
    # Self-reported certainty is a hint, not verified confidence.
    confidence: float = Field(ge=0, le=1)


class InlineComment(BaseModel):
    file_path: str
    line_number: int = Field(ge=1)
    suggestion: str
    severity: Severity


class ReviewComment(BaseModel):
    body: str
    line: int | None = None
    path: str | None = None


class CodeReview(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    summary: str = Field(min_length=1, max_length=2000)
    findings: list[Finding] = Field(max_length=50)
    uncertain_areas: list[str] = Field(max_length=10)
    # Policy, not the model, owns the final decision and risk.
    risk_score: float = Field(default=0, ge=0, le=10)
    recommendation: ReviewRecommendation = ReviewRecommendation.COMMENT

    def to_markdown(self) -> str:
        from app.review.formatter import format_review_summary

        return format_review_summary(self)


class ModelReview(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    summary: str = Field(min_length=1, max_length=2000)
    findings: list[Finding] = Field(max_length=50)
    uncertain_areas: list[str] = Field(max_length=10)
