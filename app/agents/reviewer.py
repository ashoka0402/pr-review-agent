"""Evidence-first review orchestration with bounded refinement."""

import asyncio
from dataclasses import asdict

from app.agents.confidence import ConfidenceEvaluator
from app.agents.tools import ToolRegistry
from app.analysis.redaction import redact
from app.llm.model import LLMError, Usage
from app.llm.prompts import SYSTEM_PROMPT, build_refinement_prompt, build_review_prompt
from app.llm.schemas import Category, CodeReview, Finding, Severity
from app.review.publisher import ReviewPublisher
from app.review.scorer import calculate_risk_score, decide


class PrivateRepositoryDisabled(Exception):
    pass


def checked_evidence(finding, diff, sources):
    for file in diff.file_changes:
        if file.filename != finding.file_path or not file.complete:
            continue
        expected = file.added_lines.get(finding.line_number)
        if expected is None:
            return False
        source = sources.get(file.filename)
        lines = source.splitlines() if source is not None else []
        if finding.line_number > len(lines) or lines[finding.line_number - 1] != expected:
            return False
        return bool(finding.evidence.strip()) and finding.evidence.strip() in expected.strip()
    return False


def sanitize_finding(f):
    return f.model_copy(
        update={k: redact(getattr(f, k)) for k in ("title", "description", "suggestion", "evidence")}
    )


def scanner_findings(diff, heads, bases, analysis):
    findings, blockers = [], []
    for file in diff.file_changes:
        if file.filename not in analysis or not file.complete:
            continue
        path = file.filename
        head_results, base_results = analysis[path]
        lines = heads[path].splitlines()
        base_lines = bases.get(path, "").splitlines()
        if file.status != "added" and any(
            n > len(base_lines) or base_lines[n - 1] != val for n, val in file.removed_lines.items()
        ):
            continue
        for name, result in head_results.items():
            if result.status != "ok":
                continue
            old = base_results.get(name)
            if file.status != "added" and (not old or old.status != "ok"):
                continue
            old_diagnostics = old.diagnostics if old else []
            for issue in result.diagnostics:
                # Only report introduced diagnostics, not relocated unchanged warnings.
                if issue.line not in file.added_lines or issue.line > len(lines):
                    continue
                line = lines[issue.line - 1]
                if line != file.added_lines[issue.line] or not line.strip():
                    continue
                preexisting = any(
                    x.rule == issue.rule
                    and (
                        (issue.symbol and x.symbol == issue.symbol and x.value >= issue.value)
                        or (
                            not issue.symbol
                            and x.message == issue.message
                            and 1 <= x.line <= len(base_lines)
                            and base_lines[x.line - 1].strip() == line.strip()
                        )
                    )
                    for x in old_diagnostics
                )
                if preexisting:
                    continue
                f = Finding(
                    category=Category.SECURITY if issue.tool == "bandit" else Category.CODE_QUALITY,
                    severity=Severity(issue.severity),
                    title=f"{issue.tool}: {issue.rule}",
                    description=issue.message,
                    suggestion="Inspect the cited change and resolve the analyzer finding.",
                    file_path=path,
                    line_number=issue.line,
                    evidence=line.strip()[:500],
                    confidence=0.9,
                )
                findings.append(sanitize_finding(f))
                # Static findings are reproducible signals, not infallible vulnerabilities.
                # Only high severity Bandit results can request changes under the policy.
                if issue.tool == "bandit" and issue.severity == "high" and issue.confidence == "HIGH":
                    blockers.append(f)
    return findings, blockers


def deduplicate(findings):
    unique = {}
    for f in findings:
        # One finding per category and line; prefer deterministic evidence (first).
        unique.setdefault((f.file_path, f.line_number, f.category), f)
    return list(unique.values())[:50]


class PRReviewer:
    def __init__(self, settings, github_client, llm_client, store=None):
        self.settings = settings
        self.tools = ToolRegistry(settings, github_client, store)
        self.llm_client = llm_client
        self.confidence_evaluator = ConfidenceEvaluator()
        self.publisher = ReviewPublisher(github_client, self.tools.diff_fetcher)

    def _prompt_payload(self, diff, heads, static, context):
        # Budget each complete file patch rather than silently chopping a hunk.
        budget = self.settings.LLM_MAX_INPUT_BYTES - len(SYSTEM_PROMPT.encode()) - 4096
        payload = {
            "title": redact(diff.title)[:400],
            "description": redact(diff.description)[:1500],
            "patches": [],
            "static_findings": [f.model_dump(mode="json") for f in static[:30]],
            "risk_signals": [redact(x) for x in context["risk_signals"]],
        }
        # Prioritize critical files, then paths deterministically.
        priority = sorted(
            diff.file_changes,
            key=lambda f: (not any(f.filename in x for x in context["risk_signals"]), f.filename),
        )
        selected = set()
        # Add relevant changed-file symbol signatures within the same budget.
        payload["symbols"] = {}
        for f in priority:
            if not f.patch or not f.complete:
                continue
            item = {"path": f.filename, "patch": redact(f.patch)}
            payload["patches"].append(item)
            if len(build_review_prompt(payload).encode()) > budget:
                payload["patches"].pop()
            else:
                selected.add(f.filename)
                if f.filename in context["symbols"]:
                    payload["symbols"][f.filename] = context["symbols"][f.filename]
                    if len(build_review_prompt(payload).encode()) > budget:
                        payload["symbols"].pop(f.filename)
        return payload, selected, budget

    async def review_pr(self, job):
        auth = {"installation_id": job.installation_id, "repository_id": job.repository_id}
        args = (job.owner, job.repo, job.pr_number)
        diff = await self.tools.diff_fetcher.fetch_pr_diff(*args, job.head_sha, job.base_sha, **auth)
        if diff.private and not self.settings.ALLOW_PRIVATE_REPOSITORIES:
            raise PrivateRepositoryDisabled()
        heads, bases = await self.tools.fetch_changed(job.owner, job.repo, diff, **auth)
        analysis = await self.tools.static_analysis(heads, bases, job.repository_id)
        static, blockers = scanner_findings(diff, heads, bases, analysis)
        context = self.tools.context(diff, heads)
        payload, selected, budget = self._prompt_payload(diff, heads, static, context)
        omissions = list(diff.omissions)
        omitted = {f.filename for f in diff.file_changes if f.patch} - selected
        omissions.extend(f"Outside inference budget: {p}" for p in sorted(omitted))
        for f in diff.file_changes:
            if f.status == "removed":
                omissions.append(f"Removed file requires human review: {f.filename}")
            if f.filename in heads:
                lines = heads[f.filename].splitlines()
                if any(n > len(lines) or lines[n - 1] != value for n, value in f.added_lines.items()):
                    omissions.append(f"Head patch did not match source: {f.filename}")
            if f.filename in bases:
                lines = bases[f.filename].splitlines()
                if any(n > len(lines) or lines[n - 1] != value for n, value in f.removed_lines.items()):
                    omissions.append(f"Base patch did not match source: {f.filename}")
            if f.status != "removed" and f.patch and f.filename not in heads:
                omissions.append(f"Head source unavailable: {f.filename}")
            if f.status not in {"added", "removed"} and f.patch and f.filename not in bases:
                omissions.append(f"Base source unavailable: {f.filename}")
            if f.status != "removed" and f.patch and not f.filename.endswith(".py"):
                omissions.append(f"No deterministic language analyzer: {f.filename}")
        expected = ok = 0
        for path, (current, old) in analysis.items():
            for name, outcome in current.items():
                expected += 1
                base_ok = path not in bases or (name in old and old[name].status == "ok")
                if outcome.status == "ok" and base_ok:
                    ok += 1
                else:
                    omissions.append(
                        f"{name} {outcome.status if outcome.status != 'ok' else 'base unavailable'}: {path}"
                    )

        usage = Usage()
        if self.tools.store:

            async def reserve(estimated, output):
                return await asyncio.to_thread(
                    self.tools.store.reserve_inference, job, estimated, output, self.settings
                )

            async def record(input_tokens, output_tokens):
                await asyncio.to_thread(
                    self.tools.store.record_inference_usage, job, input_tokens, output_tokens
                )

            usage.reserve_callback = reserve
            usage.usage_callback = record
        findings = list(static)
        uncertain, rejected, model_ok, model_accepted = [], 0, False, 0
        routine = not context["risk_signals"] and not static and diff.size_category == "small"
        review = None
        if selected:
            await self.tools.diff_fetcher.current(*args, job.head_sha, job.base_sha, **auth)
            try:
                review = await self.llm_client.generate_review(
                    SYSTEM_PROMPT, build_review_prompt(payload), usage, routine=routine
                )
            except LLMError:
                omissions.append("Initial model review unavailable or invalid")
        if review:
            model_ok = True
            uncertain = [redact(x)[:300] for x in review.uncertain_areas]
            valid = [
                f for f in review.findings if f.file_path in selected and checked_evidence(f, diff, heads)
            ]
            rejected = len(review.findings) - len(valid)
            model_accepted = len(valid)
            # Evidence verifies location/excerpt, not semantic correctness.
            findings += [sanitize_finding(f) for f in valid]
            for _ in range(self.settings.AGENT_MAX_ITERATIONS):
                provisional = self.confidence_evaluator.evaluate(
                    files_total=diff.files_changed,
                    files_reviewed=len(selected),
                    tools_expected=expected,
                    tools_ok=ok,
                    valid_findings=model_accepted,
                    rejected_findings=rejected,
                    unresolved=uncertain,
                    model_ok=True,
                )
                if (
                    not uncertain
                    and not rejected
                    and provisional.overall_score >= self.settings.AGENT_CONFIDENCE_THRESHOLD
                ):
                    break
                await self.tools.diff_fetcher.current(*args, job.head_sha, job.base_sha, **auth)
                related = await self.tools.related_context(job.owner, job.repo, diff, heads, **auth)
                # Missing analyzer coverage cannot be fixed by repeating the same prompt.
                if not related and not uncertain and not rejected:
                    break
                refinement = {**payload, "related_context": {}}
                for p, source in related.items():
                    refinement["related_context"][p] = redact(source)[:2500]
                    if len(build_refinement_prompt(refinement, uncertain).encode()) > budget:
                        refinement["related_context"].pop(p)
                try:
                    improved = await self.llm_client.generate_review(
                        SYSTEM_PROMPT,
                        build_refinement_prompt(refinement, uncertain or ["Recheck unsupported findings"]),
                        usage,
                    )
                except LLMError:
                    omissions.append("Refinement incomplete or inference budget exhausted")
                    break
                new_valid = [
                    f
                    for f in improved.findings
                    if f.file_path in selected and checked_evidence(f, diff, heads)
                ]
                new_rejected = len(improved.findings) - len(new_valid)
                new_uncertain = [redact(x)[:300] for x in improved.uncertain_areas]
                if (new_rejected + len(new_uncertain)) <= (rejected + len(uncertain)):
                    findings = deduplicate(findings + [sanitize_finding(f) for f in new_valid])
                    rejected, model_accepted, uncertain = new_rejected, len(new_valid), new_uncertain
                else:
                    break
        if rejected:
            omissions.append(f"Suppressed {rejected} unsupported model findings")
        findings = deduplicate(findings)
        complete = bool(
            diff.complete and not omissions and not uncertain and model_ok and expected and expected == ok
        )
        confidence = self.confidence_evaluator.evaluate(
            files_total=diff.files_changed,
            files_reviewed=len(selected),
            tools_expected=expected,
            tools_ok=ok,
            valid_findings=model_accepted,
            rejected_findings=rejected,
            unresolved=uncertain,
            model_ok=model_ok,
        )
        decision = decide(self.settings, findings, blockers, complete, confidence.overall_score, diff.draft)
        code_review = CodeReview(
            summary=f"Reviewed {len(selected)} of {diff.files_changed} changed files; {len(findings)} evidence-located findings. Model findings remain advisory.",
            findings=findings,
            uncertain_areas=uncertain,
            risk_score=calculate_risk_score(findings, context["risk_signals"], complete),
            recommendation=decision,
        )
        result = {
            "review": code_review.model_dump(mode="json"),
            "confidence": confidence.overall_score,
            "coverage": f"{len(selected)}/{diff.files_changed} files; {ok}/{expected} analyzer checks",
            "complete": complete,
            "omissions": [redact(x) for x in omissions],
            "usage": asdict(usage),
            "iterations": max(0, usage.calls - 1),
            "risk_signals": [redact(x) for x in context["risk_signals"]],
        }
        return result, code_review, diff
