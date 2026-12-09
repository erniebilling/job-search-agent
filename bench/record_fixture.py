"""Record a test fixture for docs/model-test-plan.md: one search through
openserp, plus the page behind every search result, so the phase 1 tests can
answer any model's search and page choices from the recording, and every
model is tested on identical input.

Standard library only (runs on the Mac's Python 3.9). Point it at openserp,
for example through a port-forward:

    kubectl -n openserp port-forward svc/openserp 7000:80
    python3 bench/record_fixture.py F1 "senior graphic or brand designer positions Bend Oregon remote United States" \
        --preferences-file prefs.txt

Writes bench/fixtures/<name>/ (git-ignored: fixtures hold the candidate's
preferences; the CV is not copied, tests read it from the live profile):

    meta.json      query, preferences, date, openserp engines, page fetch results
    search.json    the search results, exactly as search_jobs would return them
    pages/NN.md    the full extracted text of result NN (missing if the fetch failed)
    labels.json    answer key draft: one entry per result, "kind" to be set by hand
"""
import argparse
import datetime
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

LINK_RE = re.compile(r"\]\((https?://[^)\s]+)\)")


def get(url, timeout):
    req = urllib.request.Request(url, headers={"User-Agent": "jobfit-bench"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("name")
    ap.add_argument("query")
    ap.add_argument("--preferences-file", required=True)
    ap.add_argument("--openserp", default="http://127.0.0.1:7000")
    ap.add_argument("--limit", type=int, default=10)
    ap.add_argument("--delay", type=float, default=3.0, help="seconds between page fetches, to avoid site blocks")
    args = ap.parse_args()

    out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", args.name)
    if os.path.exists(out):
        sys.exit(f"{out} already exists; pick a new name or move it aside")
    os.makedirs(os.path.join(out, "pages"))

    # Same request and result shape as jobfit.tools.search_jobs.
    raw = json.loads(get(f"{args.openserp}/mega/search?" + urllib.parse.urlencode({"text": args.query, "limit": args.limit}), 120))
    items = raw.get("results", [])[: args.limit]
    results = [
        {"title": i.get("title", "Untitled"), "url": i.get("url"), "description": i.get("snippet", "")}
        for i in items if isinstance(i, dict) and i.get("url")
    ]
    print(f"search: {len(results)} results; engines {raw.get('meta', {}).get('engines_responded')}")

    fetches = []
    for n, r in enumerate(results):
        if n:
            time.sleep(args.delay)
        page_url = f"{args.openserp}/extract?" + urllib.parse.urlencode({"url": r["url"], "format": "markdown"})
        t = time.time()
        try:
            text = get(page_url, 150)
            with open(os.path.join(out, "pages", f"{n:02d}.md"), "w") as f:
                f.write(text)
            fetches.append({"n": n, "url": r["url"], "ok": True, "chars": len(text),
                            "links": len(set(LINK_RE.findall(text))), "secs": round(time.time() - t, 1)})
        except (urllib.error.URLError, TimeoutError) as exc:
            fetches.append({"n": n, "url": r["url"], "ok": False, "error": str(exc)[:200], "secs": round(time.time() - t, 1)})
        f_ = fetches[-1]
        print(f"  {n:02d} {'ok ' if f_['ok'] else 'ERR'} {f_.get('chars', '')!s:>6} chars  {r['url'][:90]}")

    with open(os.path.join(out, "search.json"), "w") as f:
        json.dump(results, f, indent=1, ensure_ascii=False)
    with open(os.path.join(out, "meta.json"), "w") as f:
        json.dump({
            "name": args.name,
            "query": args.query,
            "preferences": open(args.preferences_file).read().strip(),
            "recorded_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "openserp_meta": raw.get("meta"),
            "fetches": fetches,
        }, f, indent=1, ensure_ascii=False)
    # Answer key draft. kind: "posting" (one specific opening), "listing" (a page
    # of openings), or "neither" (agency, company homepage, article, ...).
    # postings: for listing pages, the individual openings visible on the page.
    with open(os.path.join(out, "labels.json"), "w") as f:
        json.dump([{"n": n, "url": r["url"], "title": r["title"], "kind": None, "postings": []}
                   for n, r in enumerate(results)], f, indent=1, ensure_ascii=False)
    ok = sum(x["ok"] for x in fetches)
    print(f"saved {out}: {ok}/{len(results)} pages fetched")


main()
