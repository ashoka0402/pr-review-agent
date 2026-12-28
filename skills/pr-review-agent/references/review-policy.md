# Evidence and review policy

## Coverage contract

The collector compares committed snapshots, not the working tree. It resolves
both input refs to commit objects and computes the merge base. It reads only
regular UTF-8 Git blobs, never follows symlinks or submodules. Renames are compared
with the old path when recognized by Git. A generated or sensitive filename or a
potential secret pattern suppresses the file; this is a best-effort heuristic,
not a complete secret scanner or data-loss prevention boundary. Limitations must
appear in the report. Never reveal suspected secrets.

Defaults: up to 20 files (maximum 40), 90 seconds (maximum 120), 120 KB and 4,000
lines per snapshot, 16,000 characters per displayed patch and 96,000 total,
200 findings. Deleted files and pure removals need human/agent examination using
authorized base context; no new-side findings are fabricated. Source comparison
uses a sequence matcher and synthetic unified diffs; it is not the host's exact
inline-comment coordinate system. No external network or package installs.

The AST check detects Python syntax errors relative to the runtime's supported
grammar. Ruff checks default lint rules; Bandit reports medium/high static
security signals, including ignored nosec markers; Radon checks functions above
complexity 10. Tools use temporary source snapshots, fixed flags and a minimized
environment. They must be trusted installed executables located outside the
target repository. Use an isolated host for untrusted inputs; subprocess limits
are not a dedicated sandbox. An unavailable/disabled/failed scanner is not a pass.

The baseline uses matching rule, diagnostic message and normalized source line,
consuming unchanged hits first; only new diagnostics on added/modified head lines
are returned. This is conservative, not semantic equivalence. For example, a
new bug in a modified function can surface on an unchanged line and be missed.
Complexity findings may anchor on an unchanged definition and be missed. Inspect
these cases during agent reasoning. For new files, base scan is not applicable.

## Findings

| Severity | Criteria |
| --- | --- |
| Critical | Credible catastrophic data loss, authentication bypass or equivalent severe failure, with concrete changed-code evidence. |
| High | Significant security or availability regression, wrong results, broken core behavior, or serious concurrency failure. |
| Medium | Material edge case, resource problem, failure handling, compatibility or test gap with a concrete scenario. |
| Low | Localized, actionable maintainability or correctness concern. Omit purely subjective style. |

For each candidate record the evidence and failure trigger, impact, severity,
minimal fix, and a focused regression test. Mark origin as scanner or agent;
a scanner signal is reproducible but may need additional semantic validation.
External advisory findings require a credible affected-version match.
Avoid duplicate symptoms from the same root cause.

## Honest verdicts

- **Changes recommended**: a material evidenced regression needs correction.
- **Human review recommended**: no material issue found in the reviewed scope,
  but ambiguity, missing context, incomplete coverage or human approval remains.
- **Insufficient evidence**: target/patch/source unavailable or coverage too
  limited to support a meaningful recommendation.

No verdict represents a certification or permission to merge.
