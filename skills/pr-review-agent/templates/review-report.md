# PR review: <repository / PR or commit range>

**Reviewed revision:** <head SHA or unavailable>
**Comparison base:** <merge-base SHA or unavailable>
**Recommendation:** Changes recommended / Human review recommended / Insufficient evidence

## Findings

For each finding, list in descending severity:

- **[High/Medium/Low/Critical] Title — path:head-line**
  - Evidence: exact relevant source excerpt or diff hunk (omit sensitive values).
  - Impact: concrete failure scenario and consequence.
  - Fix: smallest actionable correction.
  - Regression test: focused test or reproduction.
  - Origin: scanner/tool + rule or agent; verification status and limitations.

If none, say "No actionable issue found in the reviewed scope" only when enough
evidence was reviewed; otherwise say insufficient evidence.

## Coverage and limitations

- Files reviewed / total; omitted, unsupported, deleted or unavailable files.
- Deterministic checks: AST, Ruff, Bandit, Radon (ok / unavailable / failed /
  disabled / not run); do not imply non-Python deterministic coverage.
- Tests actually executed: none unless explicitly approved and run.
- External advisory/documentation checks: source URLs and dates if used,
  otherwise not run. Disclose paid calls and actual cost if available.
- Residual risks and recommended next tests.

No automatic approval, code modification or publishing.
