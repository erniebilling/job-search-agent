import json
import logging
import re

import requests
from agents import RunContextWrapper, function_tool

from jobfit.config import (
    MAX_CONSECUTIVE_REPEAT_READ_BLOCKS,
    MAX_PAGE_READS,
    MAX_SCRAPED_CHARS,
    MAX_SEARCH_CALLS,
    MAX_SEARCH_RESULTS,
    OPENSERP_BASE_URL,
)
from jobfit.context import JobFitRunContext

log = logging.getLogger(__name__)

_MARKDOWN_LINK_RE = re.compile(r"\]\((https?://[^)\s]+)\)")

# Uppercase OR/AND/NOT are boolean operators to most search engines. A real
# run copied "Bend, OR" from the preferences into the query as
# "... Bend OR remote United States", which the engines read as "either
# side", so the results lost their focus.
_SEARCH_OPERATOR_RE = re.compile(r"\b(OR|AND|NOT)\b")
_JOB_WORD_RE = re.compile(r"\b(jobs?|hiring|careers?|openings?|positions?|vacanc(y|ies))\b", re.IGNORECASE)


def normalize_search_query(query: str) -> str:
    """Lowercase uppercase search operators (the agent never means them as
    operators) and make sure the query asks for jobs. Without a job word, a
    query like "senior graphic designer Bend Oregon" ranks design agencies
    selling their services alongside, or above, actual job postings."""
    query = _SEARCH_OPERATOR_RE.sub(lambda m: m.group(1).lower(), query)
    query = " ".join(query.split())
    if not _JOB_WORD_RE.search(query):
        query = f"{query} jobs"
    return query


def _extract_linked_urls(markdown_text: str) -> set[str]:
    """Pull every url out of a markdown link in scraped page content. A
    listing/aggregator page (e.g. a jobs directory) can legitimately contain
    links to individual postings; a url a model quotes from a page it
    genuinely fetched is verifiable the same way a search result is, so
    these count as seen even though read_job_page was never called on them
    directly.

    Matches on "](" immediately before the url rather than requiring a
    balanced "[label](" pair: real pages nest links inside link labels
    (a company logo image link inside the job listing link that wraps it),
    and a naive [^\\]]* label match stops at the first "]" it finds, which is
    the nested image link's, not the real one thirty lines later. The label
    text is never used, so only the "](url)" tail needs to match."""
    return set(_MARKDOWN_LINK_RE.findall(markdown_text))


def _search_jobs_enabled(ctx: RunContextWrapper[JobFitRunContext], agent) -> bool:
    """Remove search_jobs from the model's toolset once the cap is hit, instead
    of just returning an error. A blocking error message alone was not enough:
    a real run kept calling search_jobs 19 times after being told to stop,
    burning its whole turn budget on the same blocked call instead of pivoting
    to read_job_page, and never wrote a report. A tool it cannot see cannot be
    retried.

    Also disabled once read_job_page is capped: two real runs read 5 good
    pages, then used their remaining search budget to gather more urls they
    could no longer read, and on discovering read_job_page gone wrote
    <tool_call> XML as plain text instead of the report. Once reading is
    capped there is nothing left to do with more search results, so search is
    capped too, leaving write-the-report as the only option."""
    return (
        ctx.context.search_call_count < MAX_SEARCH_CALLS
        and ctx.context.read_call_count < MAX_PAGE_READS
        and ctx.context.repeat_read_block_count < MAX_CONSECUTIVE_REPEAT_READ_BLOCKS
    )


@function_tool(is_enabled=_search_jobs_enabled)
def search_jobs(ctx: RunContextWrapper[JobFitRunContext], query: str, limit: int = MAX_SEARCH_RESULTS) -> str:
    """Search the web for job listings and return compact JSON results."""
    if ctx.context.search_call_count >= MAX_SEARCH_CALLS:
        # Defense in depth in case is_enabled is ever bypassed; should not be reachable.
        log.warning(
            "search_jobs blocked: already called %d times (limit %d); forcing read_job_page instead",
            ctx.context.search_call_count,
            MAX_SEARCH_CALLS,
        )
        return json.dumps(
            {
                "error": (
                    f"search_jobs has already been called {ctx.context.search_call_count} times. "
                    "No more searching is allowed. Call read_job_page on one of the urls already "
                    "returned by search_jobs, then write the report."
                )
            }
        )
    ctx.context.search_call_count += 1
    safe_limit = max(1, min(int(limit), MAX_SEARCH_RESULTS))
    normalized = normalize_search_query(query)
    if normalized != query:
        log.info("search_jobs query rewritten from %r", query)
        query = normalized
    log.info("search_jobs query=%r limit=%d", query, safe_limit)
    response = requests.get(
        f"{OPENSERP_BASE_URL}/mega/search",
        params={"text": query, "limit": safe_limit},
        timeout=60,
    )
    response.raise_for_status()
    links = response.json().get("results", [])[:safe_limit]
    results = [
        {"title": item.get("title", "Untitled"), "url": item.get("url"), "description": item.get("snippet", "")}
        for item in links
        if isinstance(item, dict) and item.get("url")
    ]
    ctx.context.seen_urls.update(r["url"] for r in results)
    ctx.context.search_results.extend({"query": query, **r} for r in results)
    log.info("search_jobs query=%r returned %d usable results (of %d raw)", query, len(results), len(links))
    return json.dumps(results, ensure_ascii=False)


def _read_job_page_enabled(ctx: RunContextWrapper[JobFitRunContext], agent) -> bool:
    """Remove read_job_page from the model's toolset once the count cap is
    hit, for the same reason search_jobs is disabled above: a blocking error
    message alone did not stop a real run from calling it 24+ times (ping-
    ponging between the same two thin urls) until MaxTurnsExceeded killed it.
    Kept enabled while under the cap even if some urls have already been
    read, since it may still be called validly on a different url; the
    per-url repeat check inside the tool handles that case.

    Also disabled after too many consecutive repeat-url blocks: a real run
    called read_job_page on the same already-read url 15 times in a row,
    getting the "already read" error every time without ever incrementing
    read_call_count (that only counts successful new reads), so the count
    cap alone never kicked in. Repeatedly re-requesting the same url is not
    going anywhere new, so this is treated the same as hitting the count cap."""
    return (
        ctx.context.read_call_count < MAX_PAGE_READS
        and ctx.context.repeat_read_block_count < MAX_CONSECUTIVE_REPEAT_READ_BLOCKS
    )


@function_tool(is_enabled=_read_job_page_enabled)
def read_job_page(ctx: RunContextWrapper[JobFitRunContext], url: str) -> str:
    """Scrape one job listing URL and return markdown text."""
    if url in ctx.context.read_urls:
        ctx.context.repeat_read_block_count += 1
        log.warning(
            "read_job_page blocked: url already read this run (consecutive repeat block %d/%d): %s",
            ctx.context.repeat_read_block_count,
            MAX_CONSECUTIVE_REPEAT_READ_BLOCKS,
            url,
        )
        return json.dumps(
            {
                "error": (
                    "This url has already been read. Re-reading it will not return new "
                    "content. Call read_job_page on a different url, or stop and write the report."
                )
            }
        )
    ctx.context.repeat_read_block_count = 0
    if ctx.context.read_call_count >= MAX_PAGE_READS:
        # Defense in depth in case is_enabled is ever bypassed; should not be reachable.
        log.warning(
            "read_job_page blocked: already called %d times (limit %d); forcing report instead",
            ctx.context.read_call_count,
            MAX_PAGE_READS,
        )
        return json.dumps(
            {
                "error": (
                    f"read_job_page has already been called {ctx.context.read_call_count} times. "
                    "No more reading is allowed. Stop using tools and write the report now."
                )
            }
        )
    log.info("read_job_page url=%s", url)
    ctx.context.read_call_count += 1
    ctx.context.read_urls.add(url)
    try:
        response = requests.get(
            f"{OPENSERP_BASE_URL}/extract",
            params={"url": url, "format": "markdown"},
            timeout=120,
        )
        response.raise_for_status()
    except requests.RequestException as exc:
        log.warning("read_job_page failed url=%s error=%s", url, exc)
        return ""
    text = response.text[:MAX_SCRAPED_CHARS]
    ctx.context.seen_urls.add(url)
    # Extracted from the full response, not just the truncated text sent to
    # the model: a url appearing anywhere on a page the agent genuinely
    # fetched is a real fact about that page, even if it fell past the
    # MAX_SCRAPED_CHARS cutoff the model actually saw. One real page put its
    # first job listing link at character offset 25000 on an 8000-char cutoff.
    linked_urls = _extract_linked_urls(response.text)
    ctx.context.seen_urls.update(linked_urls)
    ctx.context.page_texts[url] = response.text
    for linked_url in linked_urls:
        ctx.context.link_sources.setdefault(linked_url, url)
    log.info(
        "read_job_page url=%s fetched %d chars (truncated to %d), found %d linked urls on the full page",
        url,
        len(response.text),
        len(text),
        len(linked_urls),
    )
    return text
