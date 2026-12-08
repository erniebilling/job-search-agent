"""Check a report's ranked jobs against what the run actually read.

The report writer can pair a real link with a company that is not behind it.
Run 181 (2026-12-08) ranked three of the candidate's own past employers from
the CV (Databricks, Hitachi Vantara, Aera Technology) as job openings, each
with a ZipRecruiter or Indeed search link the run had really seen, so the
"was this url seen" check alone let them through.

A ranked job counts as verified when its company name appears in the text
behind its own link: the search result's title and snippet, the page itself
if it was read, or the page it was linked from. Unverified jobs are flagged
in the report, not removed: the Best Match and Job Notes sections are the
model's own prose and may still describe them, so a warning at the top is
clearer than rows silently going missing from the table.

This is a weak check for listing pages (any company on the page passes), but
it reliably catches names taken from somewhere other than the linked page.
"""
import logging
import re
from dataclasses import dataclass

from jobfit.context import JobFitRunContext

log = logging.getLogger(__name__)

_NON_WORD_RE = re.compile(r"[^0-9a-z]+")
_PLACEHOLDER_COMPANIES = {"", "unknown", "n a", "na", "none", "not specified", "not listed", "confidential"}
UNVERIFIED_MARK = "⚠ unverified"


@dataclass
class EntryCheck:
    rank: int | None
    title: str
    company: str
    url: str
    verified: bool
    reason: str | None = None


def _normalize(text: str) -> str:
    return " ".join(_NON_WORD_RE.sub(" ", text.lower()).split())


def source_text_for(url: str, ctx: JobFitRunContext) -> str:
    """Everything the run saw behind one url, as one string."""
    parts = [f"{r.get('title', '')} {r.get('description', '')}" for r in ctx.search_results if r.get("url") == url]
    if url in ctx.page_texts:
        parts.append(ctx.page_texts[url])
    linked_from = ctx.link_sources.get(url)
    if linked_from and linked_from in ctx.page_texts:
        parts.append(ctx.page_texts[linked_from])
    return "\n".join(parts)


def check_ranked_entries(entries: list[dict], ctx: JobFitRunContext, cv_text: str) -> list[EntryCheck]:
    """entries: ranked (not rejected) rows from report_parser.parse_ranked_jobs."""
    normalized_cv = _normalize(cv_text or "")
    checks = []
    for entry in entries:
        company = (entry.get("company") or "").strip()
        url = entry.get("url") or ""
        normalized_company = _normalize(company)
        source = _normalize(source_text_for(url, ctx)) if url else ""
        reason = None
        if normalized_company in _PLACEHOLDER_COMPANIES:
            reason = "no company named, so it could not be checked"
        elif not source:
            reason = "its link was not returned by any search or found on any page read"
        elif f" {normalized_company} " not in f" {source} ":
            reason = "company not found on the linked page or search result"
            if normalized_company and f" {normalized_company} " in f" {normalized_cv} ":
                reason += "; it appears in your CV"
        checks.append(
            EntryCheck(
                rank=entry.get("rank"),
                title=entry.get("title") or "",
                company=company,
                url=url,
                verified=reason is None,
                reason=reason,
            )
        )
    for check in checks:
        if not check.verified:
            log.warning(
                "Unverified ranked job #%s %r at %r (%s): %s",
                check.rank, check.title, check.company, check.url, check.reason,
            )
    log.info("Verified %d of %d ranked jobs against the pages read", sum(c.verified for c in checks), len(checks))
    return checks


def _note(checks: list[EntryCheck]) -> str:
    unverified = [c for c in checks if not c.verified]
    if not unverified:
        subject = "the ranked job names" if len(checks) == 1 else f"all {len(checks)} ranked jobs name"
        return f"> **Checked against the pages read:** {subject} a company found behind their own link."
    lines = [
        f"> **Checked against the pages read:** {len(unverified)} of {len(checks)} ranked jobs could not be "
        "verified and may be made up. They are marked "
        f"\"{UNVERIFIED_MARK}\" below, and anything this report says about them should not be trusted:",
        ">",
    ]
    for c in unverified:
        rank = f"#{c.rank} " if c.rank is not None else ""
        lines.append(f"> - {rank}{c.title} at {c.company or '(no company)'}: {c.reason}")
    return "\n".join(lines)


def annotate_report(report_markdown: str, checks: list[EntryCheck]) -> str:
    """Mark unverified rows in the Ranked Jobs table and put a short
    verification note under the report's title (and date stamp)."""
    if not checks:
        return report_markdown
    flagged = {(c.rank, c.company) for c in checks if not c.verified}
    lines = report_markdown.splitlines()
    in_ranked = False
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("## "):
            in_ranked = stripped.startswith("## Ranked Jobs")
            continue
        if not (in_ranked and stripped.startswith("|")):
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        if len(cells) < 6 or not cells[0].isdigit():
            continue
        if (int(cells[0]), cells[2]) in flagged:
            cells[2] = f"{cells[2]} {UNVERIFIED_MARK}"
            lines[i] = "| " + " | ".join(cells) + " |"

    # After the "*Generated on ...*" stamp if present, else after the title.
    insert_at = 0
    for i, line in enumerate(lines[:6]):
        if line.startswith("*Generated on") or line.startswith("# JobFit AI Report"):
            insert_at = i + 1
    lines[insert_at:insert_at] = ["", _note(checks), ""]
    return "\n".join(lines)
