"""Track B: the report writer (phase 2) on a recorded fixture.

A scripted search model makes the fixture's search and reads a fixed set of
pages through the app's real tools (openserp answered from the fixture), then
the app's own run_jobfit_once hands the conversation to the real report
model, exactly as in production: same prompt, same length cap, same heading
fix and retry. Every report model therefore sees identical input.

With --compact MAPFILE (Track C3), each page read returns the job openings
the map step extracted from it (run_map.py), as a short list of Markdown
links, instead of the raw page; the pages read are the map run's pages.

Which pages are read (--reads):
  auto            the first 5 search results that have a recorded page (default)
  0,1,5,6,9       these result numbers, in this order
  phase1:FILE     the pages a phase 1 run chose, from its results file

    python bench/run_phase2.py MODEL FIXTURE --base-url http://pi5-llm-1:8091/v1 [--cv profile.json]

Writes bench/results/phase2/<FIXTURE>/<MODEL>.json (and the report next to
it as .md). Score with score.py.
"""
import argparse
import asyncio
import datetime
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # repo root, for jobfit and bench

from bench.fixture import (
    Fixture,
    configure_env,
    make_scripted_search_model,
    make_timed_model,
    run_context_dump,
    save_result,
    serve_fixture,
)


def compact_pages(map_run: dict) -> dict[str, str]:
    """What read_job_page returns for each page in a C3 run. Markdown links,
    so the app's own checks (seen urls, grounding) work as for raw pages."""
    by_page = {p["url"]: [] for p in map_run["pages"]}
    for job in map_run["compact"]:
        by_page[job["page"]].append(job)
    out = {}
    for url, jobs in by_page.items():
        if not jobs:
            out[url] = "No job openings were found on this page."
            continue
        lines = ["Job openings found on this page:", ""]
        for j in jobs:
            work = j.get("work") or ("remote" if j.get("remote") else "not stated")
            lines.append(f"- [{j.get('title') or 'Untitled'}]({j['url']}): {j.get('company') or 'company not listed'}; "
                         + ("" if j.get("location", "") is None else f"location: {j.get('location') or 'not listed'}; ")
                         + f"work arrangement: {work}"
                         + (f"\n  From the page: {j['details']}" if j.get("details") else ""))
        out[url] = "\n".join(lines)
    return out


# Report rules that do not fit compact input: the map step already decided
# which pages hold openings, and backfilling from search results made the
# 4B list a Google bot-check result as a Google job (F3).
_BACKFILL_RULES = [
    "- Include at least 5 jobs in Job Notes if search results contain at least 5 usable job openings.\n"
    "  Fewer is fine; never pad the list with results that are not job openings.\n",
    "- If fewer than 5 pages were scraped, fill the remaining entries directly from search_jobs results\n"
    "  that are clearly job openings.\n",
]
_COMPACT_RULE = (
    "- Only the job openings listed on the pages you read can go in Job Notes; never make an entry\n"
    "  from a search result alone.\n"
    "- Each job's work arrangement (remote, hybrid, onsite or not stated) was read from its page by\n"
    "  code: take it as given. Never call a job remote unless its work arrangement is remote.\n"
)


def compact_instructions(text: str) -> str:
    for rule in _BACKFILL_RULES:
        variant = rule if rule in text else rule.replace("Job Notes", "Ranked Jobs and Job Notes")
        assert variant in text, variant
        text = text.replace(variant, "")
    backfill_detail = next(l for l in text.splitlines(keepends=True) if l.startswith("- For a backfilled entry"))
    return text.replace(backfill_detail, _COMPACT_RULE)


def pick_reads(fixture: Fixture, spec: str) -> list[str]:
    if spec == "auto":
        return [r["url"] for r in fixture.results if r["url"] in fixture.pages][:5]
    if spec.startswith("phase1:"):
        run = json.load(open(spec.removeprefix("phase1:")))
        return [r["url"] for r in run["reads"]]
    return [fixture.results[int(n)]["url"] for n in spec.split(",")]


async def run(args) -> dict:
    configure_env(args.base_url, args.model)
    from jobfit import runner
    from jobfit.agent import build_agents

    from bench.code_table import NOTES_INSTRUCTIONS, build_report  # imports jobfit, so after configure_env

    fixture = Fixture.load(args.fixture, args.cv)
    overrides = None
    if args.compact:
        map_run = json.load(open(args.compact))
        overrides = compact_pages(map_run)
        # A page the map step found no openings on is not read at all: given
        # "No job openings were found", the 2B still ranked it (F3, Roblox).
        with_jobs = {j["page"] for j in map_run["compact"]}
        reads = [p["url"] for p in map_run["pages"] if p["url"] in with_jobs] if args.reads == "auto" else pick_reads(fixture, args.reads)
    else:
        reads = pick_reads(fixture, args.reads)
    turns: list[dict] = []

    def build():
        agents = build_agents()
        handoff_name = agents.search.handoffs[0].tool_name
        agents.search.model = make_scripted_search_model(fixture.meta["query"], reads, turns, handoff_name)
        if args.code_table:
            agents.report.instructions = NOTES_INSTRUCTIONS
        if args.compact:
            agents.report.instructions = compact_instructions(agents.report.instructions)
        agents.report.model = make_timed_model(agents.report.model, args.base_url, turns, "report")
        return agents

    runner.build_agents = build
    started = datetime.datetime.now(datetime.timezone.utc).isoformat()
    t0 = time.time()
    error = report = ctx = None
    with serve_fixture(fixture, overrides) as server:
        try:
            report, ctx = await runner.run_jobfit_once(fixture.cv_text, fixture.preferences)
            if args.code_table:
                report = build_report(report)
        except Exception as exc:
            error = repr(exc)
    report_turns = [t for t in turns if t["role"] == "report"]
    return {
        "track": "phase2",
        "model": args.model,
        "fixture": args.fixture,
        "base_url": args.base_url,
        "reads_spec": args.reads,
        "compact": args.compact,
        "code_table": args.code_table,
        "started": started,
        "wall_secs": round(time.time() - t0, 1),
        "error": error,
        "reads": list(server.reads),
        "turns": turns,
        # The model's own text before extract_report tidies it (heading check).
        "raw_output": report_turns[-1].get("text") if report_turns else None,
        "report": report,
        "context": run_context_dump(ctx) if ctx else None,
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("model", help="model name sent to the server (llama-server alias or GGUF name)")
    ap.add_argument("fixture")
    ap.add_argument("--base-url", default="http://pi5-llm-1:8091/v1")
    ap.add_argument("--cv", help="CV text file, or profile JSON with cv_text, for fixtures without their own")
    ap.add_argument("--reads", default="auto")
    ap.add_argument("--compact", metavar="MAPFILE", help="Track C3: serve each page as the jobs a run_map.py run extracted")
    ap.add_argument("--code-table", action="store_true",
                    help="the model writes only Job Notes; code builds Best Match and Ranked Jobs (bench/code_table.py)")
    ap.add_argument("--label", help="results file name instead of the model name")
    args = ap.parse_args()
    data = asyncio.run(run(args))
    path = save_result("phase2c" if args.compact else "phase2", args.fixture, args.label or args.model, data)
    if data["report"]:
        with open(path.removesuffix(".json") + ".md", "w") as f:
            f.write(data["report"])
    last = next((t for t in reversed(data["turns"]) if t["role"] == "report"), {})
    print(f"{args.model} {args.fixture}: {'error ' + data['error'] if data['error'] else 'report'} in {data['wall_secs']}s, "
          f"{last.get('input_tokens')} prompt / {last.get('output_tokens')} output tokens, server {last.get('server')}")
    print(f"saved {path}")


if __name__ == "__main__":
    main()
