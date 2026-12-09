"""Track A: the search agent (phase 1) on a recorded fixture.

Runs the app's own run_jobfit_once with the real search model and a stub
report writer (the report is Track B's job), with openserp answered from the
fixture. Logs each model turn, the queries as the model wrote them, the pages
it chose, and how its turn ended.

    python bench/run_phase1.py MODEL FIXTURE --base-url http://pi5-llm-1:8091/v1 [--cv profile.json]

Writes bench/results/phase1/<FIXTURE>/<MODEL>.json. Score with score.py.
"""
import argparse
import asyncio
import datetime
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # repo root, for jobfit and bench

from bench.fixture import Fixture, configure_env, make_stub_model, make_timed_model, run_context_dump, save_result, serve_fixture

STUB_REPORT = "# JobFit AI Report\n\n## Best Match\n\n- (bench stub: phase 1 only)"


async def run(args) -> dict:
    configure_env(args.base_url, args.model)
    from jobfit import runner
    from jobfit.agent import build_agents

    fixture = Fixture.load(args.fixture, args.cv)
    turns: list[dict] = []
    state = {}

    def build():
        agents = build_agents()
        agents.search.model = make_timed_model(agents.search.model, args.base_url, turns, "search")
        agents.report.model = make_stub_model(STUB_REPORT, turns, "report")
        return agents

    runner.build_agents = build
    started = datetime.datetime.now(datetime.timezone.utc).isoformat()
    t0 = time.time()
    error = None
    ctx = None
    with serve_fixture(fixture) as server:
        try:
            _, ctx = await runner.run_jobfit_once(fixture.cv_text, fixture.preferences)
        except Exception as exc:  # a model failure is a result, not a crash
            error = repr(exc)
        state.update(raw_queries=list(server.raw_queries), searches=list(server.searches), reads=list(server.reads))

    search_turns = [t for t in turns if t["role"] == "search"]
    called = [c["name"] for t in search_turns for c in t.get("tool_calls", [])]
    if error:
        outcome = "error"
    elif any(c.startswith("transfer_to_") for c in called):
        outcome = "handoff"
    elif any(t["role"] == "report" for t in turns):
        outcome = "reads_done"  # code ended the turn after the last allowed read
    else:
        outcome = "no_handoff"  # the search model wrote text instead
    return {
        "track": "phase1",
        "model": args.model,
        "fixture": args.fixture,
        "base_url": args.base_url,
        "started": started,
        "wall_secs": round(time.time() - t0, 1),
        "outcome": outcome,
        "error": error,
        **state,
        "turns": turns,
        "context": run_context_dump(ctx) if ctx else None,
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("model", help="model name sent to the server (llama-server alias or GGUF name)")
    ap.add_argument("fixture")
    ap.add_argument("--base-url", default="http://pi5-llm-1:8091/v1")
    ap.add_argument("--cv", help="CV text file, or profile JSON with cv_text, for fixtures without their own")
    ap.add_argument("--label", help="results file name instead of the model name")
    args = ap.parse_args()
    data = asyncio.run(run(args))
    path = save_result("phase1", args.fixture, args.label or args.model, data)
    reads = ", ".join(f"{r['kind']}" for r in data["reads"])
    print(f"{args.model} {args.fixture}: {data['outcome']} in {data['wall_secs']}s, "
          f"{len([t for t in data['turns'] if t['role'] == 'search'])} turns, queries {data['raw_queries']}, reads [{reads}]")
    print(f"saved {path}")


if __name__ == "__main__":
    main()
