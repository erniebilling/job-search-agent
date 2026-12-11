"""Rescore apply decisions from saved per-job answers, without running a model.

For every scoring run in bench/results/scoring/ (or those whose file name
contains --runs), compare these decisions with the labels:

  model        the model's own per-job decision (model_decision when a
               comparison step or code decisions replaced it)
  title        title_match alone: a match is Apply, anything else Do not apply
  tiers        title_match tiers: match Apply, unknown Maybe, conflict Do not apply
  model+chk    the model's decision, but Do not apply when detail_checks
               finds a reason (another state, part time, junior, ...)
  tiers+chk    the tiers, with the same override

With --pages, a job whose posting page was fetched (record_postings.py)
also gets the page's description and employment type for the checks; a
closed posting counts as a reason.

Relevant jobs should get Apply or Maybe; not relevant, Do not apply. A
TOTAL line per fixture sums the runs listed.

  python3 bench/rescore_decisions.py [--runs SUBSTRING] [--pages] [--detail]
"""

import argparse
import glob
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from bench.detail_checks import reasons  # noqa: E402
from bench.posting_page import parse  # noqa: E402
from bench.title_match import match  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
COLUMNS = ("model", "title", "tiers", "model+chk", "tiers+chk")
TIER = {"match": "Apply", "unknown": "Maybe", "conflict": "Do not apply"}


def ok(decision, relevant):
    return (decision in ("Apply", "Maybe")) == relevant


def fixture_text(fixture):
    path = os.path.join(HERE, "fixtures", fixture)
    meta = json.load(open(os.path.join(path, "meta.json")))
    cv = open(os.path.join(path, meta["cv_file"])).read() if meta.get("cv_file") else ""
    return meta["preferences"], cv


def posting_pages(fixture):
    """Parsed posting pages by url, if the fixture has any."""
    path = os.path.join(HERE, "fixtures", fixture)
    index = os.path.join(path, "postings.json")
    if not os.path.exists(index):
        return {}
    return {url: parse(open(os.path.join(path, v["file"])).read()) for url, v in json.load(open(index)).items()}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--runs", default="", help="only runs whose file name contains this")
    ap.add_argument("--pages", action="store_true", help="add facts from fetched posting pages to the checks")
    ap.add_argument("--detail", action="store_true", help="print every job's decisions")
    args = ap.parse_args()

    texts = {}
    pages = {}
    totals = {}
    print(f"{'fixture':8}{'run':46}" + "".join(f"{c:>11}" for c in COLUMNS))
    for path in sorted(glob.glob(os.path.join(HERE, "results", "scoring", "*", "*.json"))):
        name = os.path.basename(path)[:-5]
        if args.runs not in name:
            continue
        fixture = os.path.basename(os.path.dirname(path))
        if fixture not in texts:
            texts[fixture] = fixture_text(fixture)
            pages[fixture] = posting_pages(fixture) if args.pages else {}
        prefs, cv = texts[fixture]
        run = json.load(open(path))
        # compact is the gold file's path, relative to the repo or in the pod.
        gold = os.path.join(HERE, run["compact"].split("bench/", 1)[1])
        jobs = {j["url"]: j for j in json.load(open(gold))["compact"]}
        tally = dict.fromkeys(COLUMNS, 0)
        n = 0
        for a in run["answers"]:
            job = a.get("job") or jobs.get(a["url"], {})
            rel = job.get("relevant")
            if rel not in (True, False):
                continue
            n += 1
            m = match(a["title"], prefs)
            page = pages[fixture].get(a["url"])
            if page:
                job = {**job, "description": page["description"], "employment": page["employment"]}
            why = reasons(job, prefs, cv)
            if page and not page["found"]:
                why.append("closed")
            model = a.get("model_decision") or a.get("decision")
            got = {
                "model": model,
                "title": "Apply" if m == "match" else "Do not apply",
                "tiers": TIER[m],
                "model+chk": "Do not apply" if why else model,
                "tiers+chk": "Do not apply" if why else TIER[m],
            }
            for c in COLUMNS:
                tally[c] += ok(got[c], rel)
            if args.detail:
                print(f"    {str(rel):5} {m:8} model={model:12} {','.join(why):24} {a['title'][:50]}")
        print(f"{fixture:8}{name:46}" + "".join(f"{tally[c]:>8}/{n:<2}" for c in COLUMNS))
        t = totals.setdefault(fixture, dict.fromkeys(COLUMNS, 0) | {"n": 0})
        for c in COLUMNS:
            t[c] += tally[c]
        t["n"] += n
    for fixture, t in totals.items():
        print(f"{fixture:8}{'TOTAL':46}" + "".join(f"{t[c]:>8}/{t['n']:<2}" for c in COLUMNS))


if __name__ == "__main__":
    main()
