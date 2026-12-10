"""Score every run in bench/results/ against the fixtures' answer keys, and
write one CSV per track to bench/results/ (one row per run): phase1.csv,
phase2.csv, map.csv (C1/C2) and phase2c.csv (C3, the phase 2 checks on
compact input).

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

map (Track C1/C2)
  json_ok                     pages whose reply parsed (valid JSON, or valid lines with known link tags)
  entries / kept              entries marked as job openings / kept by code (url on the page, no duplicates)
  off_page                    job entries dropped because their url is not on the page
  own_posting                 kept entries that link to one posting (not a listing page)
  found / findable            labelled postings on the pages read that were kept / that are in the page text
  rel_found / rel_findable    the same for relevant postings
  precision                   kept entries that are labelled postings
  secs, page_secs_avg, page_secs_max, prompt_tok, out_tok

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
        **ranking_scores(ranked, postings),
        not_relevant=sum(postings.get(k, {}).get("relevant") is False for k in ranked_keys),
        out_tok=last.get("output_tokens"),
        capped=int((last.get("output_tokens") or 0) >= REPORT_MAX_TOKENS),
        in_tok=last.get("input_tokens"),
        prompt_s=server.get("prompt_secs"),
        gen_s=server.get("gen_secs"),
        secs=run["wall_secs"],
    )
    return row


def ranking_scores(ranked: list[dict], postings: dict) -> dict:
    """How well the fit scores agree with the labels (meaningful on gold input).
    rank_auc: share of (relevant, not relevant) pairs where the relevant job
    scored higher, ties counting half. decisions_ok: share of labelled jobs
    whose apply decision matches (relevant: Apply or Maybe; not: Do not apply)."""
    scored = [(postings[canonical_url(e["url"])]["relevant"], e["fit_score"] or 0, e["apply_decision"] or "")
              for e in ranked if postings.get(canonical_url(e["url"]), {}).get("relevant") in (True, False)]
    rel = [s for r, s, _ in scored if r]
    irr = [s for r, s, _ in scored if not r]
    pairs = [(a > b) + 0.5 * (a == b) for a in rel for b in irr]
    ok = [(d.strip().lower() != "do not apply") == r for r, _, d in scored]
    return {"rank_auc": round(sum(pairs) / len(pairs), 2) if pairs else "",
            "decisions_ok": f"{sum(ok)}/{len(ok)}" if ok else ""}


def score_scoring(run: dict, fx: Fixture) -> dict:
    """run_scoring.py: one request per job, report built by code."""
    answers = run["answers"]
    # With a comparison step the order is its ranking, not the per-job scores.
    ranked = [{"url": a["url"], "fit_score": -a["rank"] if a.get("rank") else a["fit"], "apply_decision": a["decision"]}
              for a in answers]
    reads = [a["prompt_read"] for a in answers[1:] if a.get("prompt_read") is not None]
    return {
        "fixture": run["fixture"], "model": run["model"], "compact": os.path.basename(run["compact"]),
        "jobs": len(answers),
        "parsed": sum(a["fit"] is not None and bool(a["decision"]) for a in answers),
        **ranking_scores(ranked, fx.postings()),
        "code_decisions": int(bool(run.get("code_decisions"))),
        "apply": sum(a["decision"] == "Apply" for a in answers),
        "maybe": sum(a["decision"] == "Maybe" for a in answers),
        "do_not_apply": sum(a["decision"] == "Do not apply" for a in answers),
        "fit_auc": ranking_scores([{"url": a["url"], "fit_score": a["fit"], "apply_decision": a.get("model_decision") or a["decision"]}
                                   for a in answers], fx.postings())["rank_auc"],
        "compare": int(bool(run.get("comparison"))),
        "compare_secs": (run.get("comparison") or {}).get("secs", ""),
        "compare_missing": len((run.get("comparison") or {}).get("missing", [])) if run.get("comparison") else "",
        "secs": run["wall_secs"],
        "job_secs_avg": round(sum(a["secs"] for a in answers) / len(answers), 1),
        "first_prompt_read": answers[0].get("prompt_read"),
        "later_prompt_read_avg": round(sum(reads) / len(reads)) if reads else "",
        "out_tok_avg": round(sum(a["output_tokens"] or 0 for a in answers) / len(answers)),
    }


def score_map(run: dict, fx: Fixture) -> dict:
    from bench.run_map import LINK_RE, posting_url

    pages = run["pages"]
    postings = fx.postings()
    labelled_postings = {canonical_url(l["url"]) for l in fx.labels if l["kind"] == "posting"}
    findable, rel_findable = set(), set()
    for page in pages:
        label = fx.label_for(page["url"])
        for p in (label or {}).get("postings", []):
            if p.get("in_page_text") is not False and not p.get("expired"):
                findable.add(canonical_url(p["url"]))
                if p.get("relevant") is True:
                    rel_findable.add(canonical_url(p["url"]))
    off_page = 0
    for page in pages:
        allowed = {canonical_url(u) for u in set(LINK_RE.findall(fx.pages.get(page["url"], ""))) | {page["url"]}}
        off_page += sum(canonical_url(posting_url(str(j.get("url") or ""))) not in allowed
                        for j in page["jobs"] if j.get("is_job_opening"))
    kept = {canonical_url(j["url"]) for j in run["compact"]}
    secs = [p["secs"] for p in pages if p.get("secs") is not None]
    return {
        "fixture": run["fixture"],
        "model": run["model"],
        "format": run.get("format", "json"),
        "servers": len(run["servers"]),
        "schema": int(run["schema"]),
        "pages": len(pages),
        "json_ok": sum(p["json_ok"] for p in pages),
        "entries": sum(bool(j.get("is_job_opening")) for p in pages for j in p["jobs"]),
        "kept": len(run["compact"]),
        "off_page": off_page,
        "own_posting": sum(k in postings or k in labelled_postings for k in kept),
        "found": len(kept & findable),
        "findable": len(findable),
        "rel_found": len(kept & rel_findable),
        "rel_findable": len(rel_findable),
        "precision": round(len(kept & (set(postings) | labelled_postings)) / len(kept), 2) if kept else "",
        "secs": run["wall_secs"],
        "page_secs_avg": round(sum(secs) / len(secs), 1) if secs else "",
        "page_secs_max": max(secs) if secs else "",
        "prompt_tok": sum(p.get("prompt_tokens") or 0 for p in pages),
        "out_tok": sum(p.get("output_tokens") or 0 for p in pages),
    }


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

    scorers = {
        "phase1": lambda run, fx: score_phase1(run, fx),
        "phase2": lambda run, fx: score_phase2(run, fx, fx.cv_text),
        "map": lambda run, fx: score_map(run, fx),
        "scoring": lambda run, fx: score_scoring(run, fx),
        "phase2c": lambda run, fx: {**score_phase2(run, fx, fx.cv_text), "compact": os.path.basename(run.get("compact") or "")},
    }
    for track, scorer in scorers.items():
        rows = []
        for path in sorted(glob.glob(os.path.join(RESULTS_DIR, track, "*", "*.json"))):
            run = json.load(open(path))
            if run.get("track") == "gold":
                continue  # gold_compact.py input, not a model run
            row = scorer(run, fixture(run["fixture"]))
            rows.append({"file": os.path.basename(path).removesuffix(".json"), **row})
        write_csv(os.path.join(RESULTS_DIR, f"{track}.csv"), rows)


if __name__ == "__main__":
    main()
