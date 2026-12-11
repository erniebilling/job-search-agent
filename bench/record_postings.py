"""Fetch the posting page behind every LinkedIn posting in a fixture's
answer key, through openserp, as production's read_job_page would.

LinkedIn search cards give only title, company and city; the posting page
has the description, seniority level and employment type. The pages are
saved for tests that need a job's details.

Standard library only (runs on the Mac). Point it at openserp, for example
through a port-forward:

    kubectl -n openserp port-forward svc/openserp 7000:80
    python3 bench/record_postings.py F4

Writes bench/fixtures/<name>/postings/<job id>.md and postings.json, which
maps each posting url to its file (git-ignored, like the fixtures).
"""
import argparse
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("name")
    ap.add_argument("--openserp", default="http://127.0.0.1:7000")
    ap.add_argument("--delay", type=float, default=3.0, help="seconds between fetches, to avoid site blocks")
    args = ap.parse_args()

    path = os.path.join(HERE, "fixtures", args.name)
    os.makedirs(os.path.join(path, "postings"), exist_ok=True)
    index_file = os.path.join(path, "postings.json")
    index = json.load(open(index_file)) if os.path.exists(index_file) else {}
    urls = []
    for label in json.load(open(os.path.join(path, "labels.json"))):
        for p in label.get("postings", []):
            if "linkedin.com/jobs/view/" in p["url"] and p["url"] not in urls and p["url"] not in index:
                urls.append(p["url"])
    print(f"{len(urls)} postings to fetch")
    for n, url in enumerate(urls):
        if n:
            time.sleep(args.delay)
        job_id = re.search(r"(\d+)/?$", url).group(1)
        req = urllib.request.Request(f"{args.openserp}/extract?" + urllib.parse.urlencode({"url": url, "format": "markdown"}),
                                     headers={"User-Agent": "jobfit-bench"})
        t = time.time()
        try:
            with urllib.request.urlopen(req, timeout=150) as r:
                text = r.read().decode("utf-8", "replace")
        except (urllib.error.URLError, TimeoutError) as exc:
            print(f"  ERR {url[:90]}: {str(exc)[:100]}")
            continue
        with open(os.path.join(path, "postings", f"{job_id}.md"), "w") as f:
            f.write(text)
        index[url] = {"file": f"postings/{job_id}.md", "chars": len(text), "secs": round(time.time() - t, 1)}
        json.dump(index, open(index_file, "w"), indent=1)
        print(f"  {n:2d} {len(text):>6} chars  {url[33:100]}", flush=True)
    print(f"saved {len(index)} postings in {path}/postings")


main()
