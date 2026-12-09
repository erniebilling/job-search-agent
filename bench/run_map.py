"""Track C1/C2: the per-page "map" step on a recorded fixture.

Each page read goes to its own model request: list the job openings on this
page. Requests are spread over the given servers, one at a time per server
(they run -np 1), so with N servers N pages are processed at once.

Two answer formats (--format), to compare what the encoding costs: the model
writes ~9x slower than it reads, so output tokens dominate the time.
- json (the plan's baseline): a JSON list with title, company, location,
  remote, url and is_job_opening, constrained to a schema by llama-server
  (--no-schema to test the model's own JSON).
- lines: code first replaces every link on the page with a short tag ([L12];
  images are dropped), and the model answers one line per opening,
  "L12 | title | company | location", or NONE. A grammar forces that shape.
  The model never copies a url, so it cannot mangle or invent one: code maps
  each tag back to its real url.

Code then builds the compact input for the report writer (C3):
- keeps entries the model marked as job openings;
- rewrites Indeed links that carry a job key (salary and click links) to the
  posting itself, https://www.indeed.com/viewjob?jk=<key>;
- drops entries whose url is neither the page itself nor a link on it;
- drops duplicates (same posting from two pages).

    python bench/run_map.py MODEL FIXTURE --servers http://pi5-llm-1:8091,http://10.42.5.17:8080 \
        [--format json|lines] [--reads auto|all|0,1,5]

Writes bench/results/map/<FIXTURE>/<LABEL>.json. Score with score.py; feed
to run_phase2.py --compact for C3.
"""
import argparse
import datetime
import json
import os
import queue
import re
import sys
import threading
import time
import urllib.parse

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # repo root, for jobfit and bench

from bench.fixture import Fixture, canonical_url, save_result

MAX_PAGE_CHARS = 8000  # the same cut as production's MAX_SCRAPED_CHARS
LINK_RE = re.compile(r"\]\((https?://[^)\s]+)\)")  # as jobfit.tools._extract_linked_urls

PROMPT = """List the job openings on this page as JSON: title, company, location, remote, url, is_job_opening.
Use only URLs that appear on the page. For a page about one job, use the page's own URL.
If the page lists no job openings (an agency, an article, an error or bot check page), return an empty list.

Page URL: {url}

Page:
{text}"""

SCHEMA = {
    "type": "object",
    "properties": {
        "jobs": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "company": {"type": "string"},
                    "location": {"type": "string"},
                    "remote": {"type": "boolean"},
                    "url": {"type": "string"},
                    "is_job_opening": {"type": "boolean"},
                },
                "required": ["title", "company", "location", "remote", "url", "is_job_opening"],
            },
        }
    },
    "required": ["jobs"],
}


LINES_PROMPT = """First decide what kind of page this is, then answer in one of these forms.

If the page lists no job openings (an agency, an article, a closed job, an error or bot check page), write only:
NONE

If the whole page is about one job opening, write one line and stop:
ONE | title | company | location

If the page lists several job openings, write LIST, then one line per opening:
LIST
LINK | title | company | location

LINK is the tag in the job's link, such as L12.
Write "remote" in the location if the job is remote. Write "not listed" for anything the page does not say.

Page:
{text}"""

# The model picks the page kind first. ONE stops after a single line and
# LIST allows at most 30 lines: the models otherwise repeat lines until
# max_tokens.
LINES_GRAMMAR = r"""root  ::= "NONE" | "ONE" rest | "LIST\n" line{1,30}
line  ::= "L" [0-9]+ rest
rest  ::= " | " field " | " field " | " field "\n"
field ::= [^|\n]+
"""

# A page with this many link tags or fewer is treated as a single posting
# (or nothing): the model gets only NONE or one ONE line, since it cannot
# tell a posting from a list itself. F3's postings have 1-3 tags; listing
# pages have dozens.
ONE_MAX_TAGS = 5

ONE_PROMPT = """If this page is about one job opening, answer in one line:
ONE | title | company | location

Write "remote" in the location if the job is remote. Write "not listed" for anything the page does not say.
If the page has no open job (an agency, an article, a closed job, an error or bot check page), write only NONE.

Page:
{text}"""

ONE_GRAMMAR = r"""root  ::= "NONE" | "ONE | " field " | " field " | " field "\n"
field ::= [^|\n]+
"""

# A page whose title names a list of jobs is never treated as a single
# posting, however few links it has (F3: Twine's board has 3 link tags).
# Only the title's first part counts: "Senior Brand Designer at IONOS -
# UX Jobs" is a posting on a site called UX Jobs.
_LIST_TITLE_RE = re.compile(r"\b(jobs|careers|openings|vacancies|positions)\b", re.I)
_TITLE_SPLIT_RE = re.compile(r"\s+[|\u2014\u2013-]\s+")


def is_list_title(title: str) -> bool:
    return bool(_LIST_TITLE_RE.search(_TITLE_SPLIT_RE.split(title or "")[0]))


# Work arrangement read from a single posting's text by code: the 2B called
# IONOS remote although its page never says so. Onsite wording wins, since
# postings mention a "remote-first culture" more loosely than "onsite role".
_ONSITE_RE = re.compile(r"\b(on-?site|in[- ]office|in person|relocat\w*)\b", re.I)
_HYBRID_RE = re.compile(r"\bhybrid\b", re.I)
# No leading \b: Indeed runs company and location together ("HovercraftRemote").
_REMOTE_RE = re.compile(r"remote(?!ly)", re.I)


def work_arrangement(text: str) -> str:
    if _ONSITE_RE.search(text):
        return "onsite"
    if _HYBRID_RE.search(text):
        return "hybrid"
    if _REMOTE_RE.search(text):
        return "remote"
    return "not stated"


def strip_remote(location: str) -> str:
    """The model's location minus its own remote claims; code says that."""
    loc = re.sub(r"\(?\b(remote|not listed)\b\)?", "", location or "", flags=re.I)
    return re.sub(r"\s{2,}", " ", loc).strip(" ,;") or "not listed"


_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_TAGGABLE_LINK_RE = re.compile(r"\]\((https?://[^)\s]+)\)")
_AUTOLINK_RE = re.compile(r"<(https?://[^>\s]+)>")


def tag_links(text: str) -> tuple[str, dict[str, str]]:
    """Replace each distinct link url with a tag (L1, L2, ...) and drop images.
    Returns the new text and tag -> url."""
    tags: dict[str, str] = {}
    by_url: dict[str, str] = {}

    def tag_for(url):
        if url not in by_url:
            by_url[url] = f"L{len(by_url) + 1}"
            tags[by_url[url]] = url
        return by_url[url]

    text = _IMAGE_RE.sub("", text)
    text = _TAGGABLE_LINK_RE.sub(lambda m: f"]({tag_for(m.group(1))})", text)
    text = _AUTOLINK_RE.sub(lambda m: f"<{tag_for(m.group(1))}>", text)
    return text, tags


def parse_lines(content: str, tags: dict[str, str], page_url: str) -> list[dict]:
    jobs = []
    for line in content.splitlines():
        parts = [p.strip() for p in line.split("|")]
        if len(parts) != 4 or not parts[0]:
            continue
        tag, title, company, location = parts
        url = page_url if tag == "ONE" else tags.get(tag, "")
        jobs.append({"title": title, "company": company, "location": location,
                     "remote": "remote" in location.lower(), "url": url, "tag": tag, "is_job_opening": True})
    return jobs


def pick_pages(fixture: Fixture, spec: str) -> list[str]:
    if spec == "all":
        return [r["url"] for r in fixture.results if r["url"] in fixture.pages]
    if spec == "auto":
        return [r["url"] for r in fixture.results if r["url"] in fixture.pages][:5]
    return [fixture.results[int(n)]["url"] for n in spec.split(",")]


def posting_url(url: str) -> str:
    """An Indeed link that carries a job key points at that posting."""
    parsed = urllib.parse.urlsplit(url.replace("&amp;", "&"))
    if parsed.netloc.endswith("indeed.com"):
        query = urllib.parse.parse_qs(parsed.query)
        jk = (query.get("jk") or query.get("vjk") or query.get("fromjk") or [None])[0]
        if jk:
            return f"https://www.indeed.com/viewjob?jk={jk}"
    return url


def extract(server: str, model: str, page_url: str, text: str, fmt: str, use_schema: bool, max_tokens: int,
            title: str = "") -> dict:
    text = text[:MAX_PAGE_CHARS]  # cut the raw page first, so both formats see the same content
    tags = {}
    if fmt == "lines":
        tagged, tags = tag_links(text)
        single = len(tags) <= ONE_MAX_TAGS and not is_list_title(title)
        prompt = (ONE_PROMPT if single else LINES_PROMPT).format(text=tagged)
    else:
        prompt = PROMPT.format(url=page_url, text=text)
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0,
        "seed": 42,
        "max_tokens": max_tokens,
        "chat_template_kwargs": {"enable_thinking": False},
    }
    if fmt == "lines":
        if use_schema:
            body["grammar"] = ONE_GRAMMAR if single else LINES_GRAMMAR
    elif use_schema:
        body["response_format"] = {"type": "json_schema", "json_schema": {"name": "jobs", "schema": SCHEMA}}
    t0 = time.time()
    rec = {"url": page_url, "server": server}
    if fmt == "lines":
        rec["single"] = single
    try:
        r = requests.post(f"{server.rstrip('/')}/v1/chat/completions", json=body, timeout=1800)
        r.raise_for_status()
        resp = r.json()
    except Exception as exc:
        rec.update(secs=round(time.time() - t0, 1), error=repr(exc)[:300], json_ok=False, jobs=[])
        return rec
    choice = resp["choices"][0]
    content = choice["message"].get("content") or ""
    timings = resp.get("timings", {})
    rec.update(
        secs=round(time.time() - t0, 1),
        finish=choice.get("finish_reason"),
        prompt_tokens=resp.get("usage", {}).get("prompt_tokens"),
        output_tokens=resp.get("usage", {}).get("completion_tokens"),
        prompt_secs=round(timings.get("prompt_ms", 0) / 1000, 2),
        gen_secs=round(timings.get("predicted_ms", 0) / 1000, 2),
        raw=content,
    )
    if fmt == "lines":
        jobs = parse_lines(content, tags, page_url)
        for job in jobs:
            if single:
                job["work"] = work_arrangement(text)
                job["location"] = strip_remote(job["location"])
            else:
                job["work"] = "remote" if job["remote"] else "not stated"
            job["remote"] = job["work"] == "remote"
        ok = content.strip() == "NONE" or (bool(jobs) and all(j["url"] for j in jobs))
        rec.update(json_ok=ok, jobs=jobs, tags=len(tags))
        if not ok:
            rec["error"] = "unparsable lines or unknown link tags"
        return rec
    try:
        parsed = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", content.strip()))
        jobs = parsed["jobs"] if isinstance(parsed, dict) else parsed
        if not isinstance(jobs, list) or not all(isinstance(j, dict) for j in jobs):
            raise ValueError("not a list of objects")
        rec.update(json_ok=True, jobs=jobs)
    except (ValueError, KeyError, TypeError) as exc:
        rec.update(json_ok=False, jobs=[], error=f"bad JSON: {exc}"[:300])
    return rec


def compact(pages: list[dict], fixture: Fixture) -> list[dict]:
    """The report writer's input: job openings with a url that is really on
    their page, one entry per posting."""
    out, seen = [], set()
    for page in pages:
        page_links = set(LINK_RE.findall(fixture.pages.get(page["url"], "")))
        allowed = {canonical_url(u) for u in page_links | {page["url"]}}
        for job in page["jobs"]:
            if not job.get("is_job_opening"):
                continue
            url = posting_url(str(job.get("url") or ""))
            key = canonical_url(url)
            if key not in allowed or key in seen:
                continue
            seen.add(key)
            out.append({**{k: job.get(k) for k in ("title", "company", "location", "remote", "work")}, "url": url, "page": page["url"]})
    return out


def run(args) -> dict:
    fixture = Fixture.load(args.fixture, need_cv=False)  # the map step never sees the CV
    urls = pick_pages(fixture, args.reads)
    servers = [s.strip() for s in args.servers.split(",") if s.strip()]
    titles = {r["url"]: r.get("title", "") for r in fixture.results}
    work = queue.Queue()
    for n, url in enumerate(urls):
        work.put((n, url))
    results = [None] * len(urls)

    def worker(server):
        while True:
            try:
                n, url = work.get_nowait()
            except queue.Empty:
                return
            rec = extract(server, args.model, url, fixture.pages[url], args.format, not args.no_schema, args.max_tokens,
                          titles.get(url, ""))
            results[n] = rec
            print(f"  {time.strftime('%T')} page {n} {rec['secs']:>6}s {'ok ' if rec['json_ok'] else 'BAD'} "
                  f"{len(rec['jobs']):2d} jobs  {server}  {url[:70]}", flush=True)

    started = datetime.datetime.now(datetime.timezone.utc).isoformat()
    t0 = time.time()
    threads = [threading.Thread(target=worker, args=(s,)) for s in servers]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    wall = round(time.time() - t0, 1)
    return {
        "track": "map",
        "model": args.model,
        "fixture": args.fixture,
        "servers": servers,
        "reads_spec": args.reads,
        "format": args.format,
        "schema": not args.no_schema,
        "started": started,
        "wall_secs": wall,
        "pages": results,
        "compact": compact(results, fixture),
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("model")
    ap.add_argument("fixture")
    ap.add_argument("--servers", default="http://pi5-llm-1:8091", help="comma-separated llama-server base urls (no /v1)")
    ap.add_argument("--reads", default="auto", help="auto (first 5 recorded pages, as run_phase2), all, or 0,1,5")
    ap.add_argument("--format", choices=["json", "lines"], default="json")
    ap.add_argument("--no-schema", action="store_true", help="do not constrain the answer (no JSON schema or line grammar)")
    ap.add_argument("--max-tokens", type=int, default=2000)
    ap.add_argument("--label", help="results file name (default MODEL, plus the server count)")
    args = ap.parse_args()
    data = run(args)
    label = args.label or f"{args.model}__{args.format}__{len(data['servers'])}srv"
    path = save_result("map", args.fixture, label, data)
    ok = sum(p["json_ok"] for p in data["pages"])
    print(f"{args.model} {args.fixture}: {len(data['pages'])} pages on {len(data['servers'])} server(s) in {data['wall_secs']}s, "
          f"{ok} valid JSON, {sum(len(p['jobs']) for p in data['pages'])} entries, {len(data['compact'])} kept")
    print(f"saved {path}")


if __name__ == "__main__":
    main()
