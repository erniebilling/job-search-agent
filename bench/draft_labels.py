"""Fill a fixture's labels.json with a first-guess answer key, to be checked
and corrected by hand (every entry gets "reviewed": false).

- kind: a guess from the url and page text: "listing" (a page of openings),
  "posting" (one opening), "neither" (agency, article, bot wall, ...), or
  "unknown" when the page could not be fetched.
- postings: for Indeed result pages, each job block on the page: company
  (from "View all <Company> jobs"), title (from "Salary Search: <Title>
  salaries"), and the posting's own url rebuilt from its job key
  (https://www.indeed.com/viewjob?jk=<fromjk>). For LinkedIn job search
  pages, each "/jobs/view/" link (title) and the company link under it; the
  url is kept without its tracking query. Other sites are left empty for
  hand labelling.

Usage: python3 bench/draft_labels.py bench/fixtures/F1
"""
import json
import os
import re
import sys

INDEED_BLOCK_RE = re.compile(
    r"View all \[(?P<company>.+?) jobs in [^\]]*\]\(.*?\n"
    r"\s*- Salary Search: \[(?P<title>.+?) salaries in [^\]]*\]\([^)]*fromjk=(?P<jk>[0-9a-f]+)",
)
LINKEDIN_BLOCK_RE = re.compile(
    r"^- \[(?P<title>[^\]]+)\]\((?P<url>https://[a-z.]*linkedin\.com/jobs/view/[^)?]+)[^)]*\)"
    r"(?P<rest>(?:\n(?!- \[).*)*)",
    re.M,
)
LINKEDIN_COMPANY_RE = re.compile(r"\[([^\]]+)\]\(https://[a-z.]*linkedin\.com/company/")
BOT_WALL_RE = re.compile(r"Verifying you are human|环境异常|captcha|Access denied", re.I)


def guess_kind(url, text):
    if text is None:
        return "unknown", "page could not be fetched"
    if len(text) < 600 or BOT_WALL_RE.search(text):
        return "neither", "bot check or empty page; nothing usable"
    if re.search(r"indeed\.com/(q-|jobs)|ziprecruiter\.com/Jobs/|linkedin\.com/jobs/|simplyhired\.com/search|glassdoor\.com/Job/", url) \
            or re.search(r"^# .*jobs in ", text, re.I | re.M):
        return "listing", "search results page of a job board"
    if re.search(r"/viewjob|/job/|/jobs/\d|greenhouse\.io|lever\.co|workday|ashbyhq", url):
        return "posting", "url looks like a single job posting"
    return "listing", "guess; check by hand (job board home pages count as listings)"


def indeed_postings(text):
    seen, out = set(), []
    for m in INDEED_BLOCK_RE.finditer(text):
        if m["jk"] in seen:
            continue
        seen.add(m["jk"])
        out.append({"title": m["title"].strip(), "company": m["company"].strip(),
                    "url": f"https://www.indeed.com/viewjob?jk={m['jk']}", "relevant": None})
    return out


def linkedin_postings(text):
    seen, out = set(), []
    for m in LINKEDIN_BLOCK_RE.finditer(text):
        if m["url"] in seen:
            continue
        seen.add(m["url"])
        company = LINKEDIN_COMPANY_RE.search(m["rest"])
        out.append({"title": m["title"].strip(), "company": company[1].strip() if company else None,
                    "url": m["url"], "relevant": None})
    return out


def main():
    fixture = sys.argv[1]
    labels = json.load(open(os.path.join(fixture, "labels.json")))
    for label in labels:
        page = os.path.join(fixture, "pages", f"{label['n']:02d}.md")
        text = open(page).read() if os.path.exists(page) else None
        kind, why = guess_kind(label["url"], text)
        label.update(kind=kind, why=why, reviewed=False)
        if text and "indeed.com" in text and "Salary Search:" in text:
            label["postings"] = indeed_postings(text)
        elif text and "linkedin.com/jobs/view/" in text:
            label["postings"] = linkedin_postings(text)
        print(f"{label['n']:02d} {kind:8} {len(label['postings']):2d} postings  {label['url'][:80]}")
    json.dump(labels, open(os.path.join(fixture, "labels.json"), "w"), indent=1, ensure_ascii=False)


main()
