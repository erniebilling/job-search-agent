"""Score every run in bench/results/ against the fixtures' answer keys, and
write bench/results/phase1.csv and bench/results/phase2.csv (one row per run).

The checks are the automatic ones in docs/model-test-plan.md:

phase 1 (search agent)
  outcome          handoff / reads_done / no_handoff / error
  bad_calls        tool calls written as text, or turns that raised errors
  repeat_blocks    reads refused because the url was already read
  q_*              the first query as the model wrote it: names the role and the
                   location, asks for jobs, uses no operators or state codes
  reads / good / neither / failed
                   pages read; how many the answer key calls a posting or
                   listing; how many are "neither"; how many had no usable page
  domains          different sites among the pages read
  turns, secs, in_tok, out_tok

phase 2 (report writer)
  report_turns                report model turns; 2 means the app had to force a retry
  heading, sections, tables   format: raw output had the heading; all 4 sections; table rows have the right cells
  ranked, notes               ranked jobs; Job Notes entries
  unseen_links                ranked or rejected links the run never saw (the parser drops these)
  dup_links                   ranked jobs sharing a link
  posting_links               ranked links to one posting (rather than a listing page)
  unverified                  ranked companies not found behind their own link (jobfit.verify)
  non_jobs                    ranked links the answer key calls "neither"
  relevant / not_relevant     ranked postings the answer key marks relevant / not relevant (incl. expired)
  out_tok, capped, prompt_s, gen_s, secs

    python bench/score.py [--cv profile.json]
"""
import argparse
import csv
import glob
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # repo root

from bench.fixture import RESULTS_DIR, Fixture, canonical_url, domain

# What the first query must contain, per fixture: any one word of each group.
QUERY_EXPECT = {
    "F1": {"role": ["designer", "design"], "location": ["oregon", "bend", "remote"]},
    "F2": {"role": ["writer", "writing", "documentation"], "location": ["remote"]},
    "F3": {"role": ["designer", "design"], "location": ["oregon", "bend", "remote"]},
}
_JOB_WORD_RE = re.compile(r"\b(jobs?|hiring|careers?|openings?|positions?|vacanc(y|ies))\b", re.I)
_OPERATOR_RE = re.compile(r"\b(OR|AND|NOT)\b|\"|\bsite:")
_STATE_CODE_RE = re.compile(r",\s*[A-Z]{2}\b")


def query_checks(fixture: str, query: str | None) -> dict:
    if not query:
        return {"query": "", "q_role": 0, "q_location": 0, "q_job_word": 0, "q_clean": 0}
    words = query.lower()
    expect = QUERY_EXPECT.get(fixture, {})
    return {
        "query": query,
        "q_role": int(any(w in words for w in expect.get("role", []))),
        "q_location": int(any(w in words for w in expect.get("location", []))),
        "q_job_word": int(bool(_JOB_WORD_RE.search(query))),
        "q_clean": int(not _OPERATOR_RE.search(query) and not _STATE_CODE_RE.search(query)),
    }


def score_phase1(run: dict, fx: Fixture) -> dict:
    search_turns = [t for t in run["turns"] if t["role"] == "search"]
    reads = run["reads"]
    ok_reads = [r for r in reads if r["ok"]]
    ctx = run.get("context") or {}
    return {
        "fixture": run["fixture"],
        "model": run["model"],
        "outcome": run["outcome"],
        "error": (run["error"] or "")[:120],
        "bad_calls": sum("<tool_call>" in (t.get("text") or "") for t in search_turns) + sum(bool(t.get("error")) for t in search_turns),
        "repeat_blocks": ctx.get("repeat_read_block_count", 0),
        "searches": len(run["searches"]),
        **query_checks(run["fixture"], run["raw_queries"][0] if run["raw_queries"] else None),
        "reads": len(reads),
        "good": sum(r["kind"] in ("posting", "listing") for r in ok_reads),
        "neither": sum(r["kind"] == "neither" for r in reads),
        "failed": sum(not r["ok"] or r["kind"] in ("unknown", "not-in-fixture") for r in reads),
        "domains": len({domain(r["url"]) for r in reads}),
        "picks": " ".join(f"{fx.labels.index(fx.label_for(r['url'])):02d}" if fx.label_for(r["url"]) else "??" for r in reads),
        "turns": len(search_turns),
        "secs": run["wall_secs"],
        "in_tok": sum(t.get("input_tokens") or 0 for t in search_turns),
        "out_tok": sum(t.get("output_tokens") or 0 for t in search_turns),
    }


def score_phase2(run: dict, fx: Fixture, cv_text: str) -> dict:
    from jobfit.config import REPORT_MAX_TOKENS
    from jobfit.context import JobFitRunContext
    from jobfit.report_parser import _find_table_rows, _split_row, parse_ranked_jobs, parse_rejected_jobs
    from jobfit.verify import check_ranked_entries

    row = {"fixture": run["fixture"], "model": run["model"], "reads_spec": run.get("reads_spec"),
           "error": (run["error"] or "")[:120]}
    report = run.get("report")
    if not report:
        return row
    report_turns = [t for t in run["turns"] if t["role"] == "report"]
    last = report_turns[-1] if report_turns else {}
    server = last.get("server") or {}

    ctx_dump = run["context"]
    ctx = JobFitRunContext(
        seen_urls=set(ctx_dump["seen_urls"]),
        search_results=ctx_dump["search_results"],
        page_texts={u: fx.pages[u] for u in ctx_dump["read_urls"] if u in fx.pages},
        link_sources=ctx_dump["link_sources"],
    )
    ranked = parse_ranked_jobs(report)
    rejected = parse_rejected_jobs(report)
    ranked_keys = [canonical_url(e["url"]) for e in ranked]
    postings = fx.postings()
    labelled_postings = {canonical_url(l["url"]) for l in fx.labels if l["kind"] == "posting"}
    neither = {canonical_url(l["url"]) for l in fx.labels if l["kind"] == "neither"}
    checks = check_ranked_entries(ranked, ctx, cv_text)

    sections = ["## Best Match", "## Ranked Jobs", "## Job Notes", "## Rejected Jobs"]
    tables_ok = all(len(_split_row(r)) == 6 for r in _find_table_rows(report, "## Ranked Jobs")) and \
        all(len(_split_row(r)) == 3 for r in _find_table_rows(report, "## Rejected Jobs"))
    notes = report.split("## Job Notes", 1)[1].split("\n## ", 1)[0] if "## Job Notes" in report else ""

    row.update(
        report_turns=len(report_turns),  # more than 1: the app forced a retry (tool call written as text)
        heading=int("# JobFit AI Report" in (run.get("raw_output") or "")),
        sections=sum(s in report for s in sections),
        tables=int(tables_ok),
        ranked=len(ranked),
        notes=len(re.findall(r"^### ", notes, re.M)),
        unseen_links=sum(not e["url"] or e["url"] not in ctx.seen_urls for e in ranked + rejected),
        dup_links=len(ranked_keys) - len(set(ranked_keys)),
        posting_links=sum(k in postings or k in labelled_postings for k in ranked_keys),
        unverified=sum(not c.verified for c in checks),
        non_jobs=sum(k in neither for k in ranked_keys),
        relevant=sum(postings.get(k, {}).get("relevant") is True for k in ranked_keys),
        not_relevant=sum(postings.get(k, {}).get("relevant") is False for k in ranked_keys),
        out_tok=last.get("output_tokens"),
        capped=int((last.get("output_tokens") or 0) >= REPORT_MAX_TOKENS),
        in_tok=last.get("input_tokens"),
        prompt_s=server.get("prompt_secs"),
        gen_s=server.get("gen_secs"),
        secs=run["wall_secs"],
    )
    return row


def write_csv(path: str, rows: list[dict]) -> None:
    if not rows:
        return
    fields = list(dict.fromkeys(k for r in rows for k in r))
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)
    print(f"wrote {path} ({len(rows)} runs)")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--cv", help="CV for fixtures without their own (grounding check)")
    args = ap.parse_args()
    fixtures = {}

    def fixture(name):
        if name not in fixtures:
            fixtures[name] = Fixture.load(name, args.cv)
        return fixtures[name]

    for track, scorer in (("phase1", score_phase1), ("phase2", score_phase2)):
        rows = []
        for path in sorted(glob.glob(os.path.join(RESULTS_DIR, track, "*", "*.json"))):
            run = json.load(open(path))
            fx = fixture(run["fixture"])
            rows.append(scorer(run, fx) if track == "phase1" else scorer(run, fx, fx.cv_text))
        write_csv(os.path.join(RESULTS_DIR, f"{track}.csv"), rows)


if __name__ == "__main__":
    main()
