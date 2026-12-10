"""Gold compact input: test report models' ranking without extraction errors.

Builds a map-run file from the fixture's labels instead of a model: a fixed
sample of the labelled postings, each with its real title, company and link,
a short excerpt of its page cut out by code, and the work arrangement read
from that excerpt by code. Feed it to the report writer with

    python bench/gold_compact.py F1
    python bench/run_phase2.py MODEL F1 --compact bench/results/map/F1/gold.json --code-table

and score.py's rank_auc and decisions_ok columns say how well the model
ranked the jobs against the labels' relevant flags.

The sample: the MAX_PAGE_READS pages with the most usable postings (not
expired, text on the page), then up to half of SAMPLE_SIZE not-relevant
postings from them and relevant ones for the rest, picked with a fixed seed,
listed in page order.
"""
import argparse
import html
import json
import os
import random
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # repo root, for jobfit and bench

from bench.fixture import RESULTS_DIR, Fixture, canonical_url
from bench.run_map import work_arrangement

SAMPLE_SIZE = 12
SEED = 1
EXCERPT_CHARS = 320

_LINK_TEXT_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_NOISE_RE = re.compile(r"<!--.*?-->|^\s*- (View all|Salary Search|See popular).*$", re.M)
_JK_RE = re.compile(r"[?&]jk=([0-9a-f]+)")


def _find(text: str, url: str) -> int:
    """Where a posting's link is on its page (Indeed links by job key)."""
    i = text.find(url)
    if i < 0 and (jk := _JK_RE.search(url)):
        i = text.find(jk.group(1))
    return i


def excerpt(text: str, url: str, page_url: str) -> str:
    """A posting's own block of its page: the top-level list item holding its
    link (Indeed, LinkedIn, most boards), or the start of a single posting."""
    if canonical_url(url) == canonical_url(page_url):
        block = re.sub(r"^#+ .*$", "", text, count=1, flags=re.M)
    else:
        i = _find(text, url)
        if i < 0:
            return ""
        start = text.rfind("\n- ", 0, i)
        end = text.find("\n- ", i)
        block = text[start + 1 if start >= 0 else max(0, i - EXCERPT_CHARS): end if end >= 0 else i + EXCERPT_CHARS]
    block = _NOISE_RE.sub("", _LINK_TEXT_RE.sub(r"\1", block))
    block = re.sub(r"\*\*|^\s*#+ .*$", "", html.unescape(block), flags=re.M)
    block = re.sub(r"\s*\n\s*(?:-\s*)?", "; ", block)
    block = re.sub(r"(;\s*)+", "; ", block).strip(" ;-")
    return block[:EXCERPT_CHARS].rsplit(" ", 1)[0] + ("..." if len(block) > EXCERPT_CHARS else "")


def build(fx: Fixture, size: int, seed: int) -> dict:
    from jobfit.config import MAX_PAGE_READS

    by_page, seen = {}, set()
    for label in fx.labels:
        text = fx.pages.get(label["url"], "")
        for p in label.get("postings", []):
            key = canonical_url(p["url"])
            if p.get("expired") or p.get("in_page_text") is False or p.get("relevant") is None or key in seen:
                continue
            if label["kind"] != "posting" and _find(text, p["url"]) < 0:
                continue
            seen.add(key)
            by_page.setdefault(label["url"], []).append(p)
    pages = sorted(by_page, key=lambda u: -len(by_page[u]))[:MAX_PAGE_READS]
    pool = [(u, p) for u in pages for p in by_page[u]]
    rng = random.Random(seed)
    irrelevant = [x for x in pool if x[1]["relevant"] is False]
    relevant = [x for x in pool if x[1]["relevant"] is True]
    chosen = rng.sample(irrelevant, min(len(irrelevant), size // 2))
    chosen += rng.sample(relevant, min(len(relevant), size - len(chosen)))
    order = {id(p): i for i, (_, p) in enumerate(pool)}
    chosen.sort(key=lambda x: order[id(x[1])])

    compact = []
    for page_url, p in chosen:
        ex = excerpt(fx.pages[page_url], p["url"], page_url)
        work = work_arrangement(ex)
        compact.append({"title": html.unescape(p["title"]), "company": html.unescape(p.get("company") or "Not listed"), "location": None,
                        "work": work, "remote": work == "remote", "details": ex,
                        "url": p["url"], "page": page_url, "relevant": p["relevant"]})
    used = [u for u in pages if any(c["page"] == u for c in compact)]
    return {"track": "gold", "fixture": fx.name, "model": "gold", "sample_size": size, "seed": seed,
            "pages": [{"url": u} for u in used], "compact": compact}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("fixture")
    ap.add_argument("--size", type=int, default=SAMPLE_SIZE)
    ap.add_argument("--seed", type=int, default=SEED)
    args = ap.parse_args()
    fx = Fixture.load(args.fixture, need_cv=False)
    run = build(fx, args.size, args.seed)
    name = "gold.json" if args.seed == SEED else f"gold-s{args.seed}.json"
    out = os.path.join(RESULTS_DIR, "map", args.fixture, name)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    json.dump(run, open(out, "w"), indent=1)
    rel = sum(c["relevant"] for c in run["compact"])
    print(f"{args.fixture}: {len(run['compact'])} postings ({rel} relevant) from {len(run['pages'])} pages -> {out}")
    for c in run["compact"]:
        print(f"  {'R' if c['relevant'] else '-'} {c['work']:<10} {c['title'][:40]:<40} {c['company'][:22]:<22} {c['details'][:70]}")


if __name__ == "__main__":
    main()
