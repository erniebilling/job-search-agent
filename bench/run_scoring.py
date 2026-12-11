"""Per-job scoring: one model request per job instead of one whole report.

In the gold-input runs no model listed every job (they stopped after 5-8
of 12 or ran out of tokens), and apply decisions were poor even when the
ranking was right. Here code asks about each job separately, with a
grammar that forces one short answer per job, then builds the report
(Best Match, Ranked Jobs, Job Notes) from the answers. Every job is
covered by construction.

The CV, preferences and instructions come first and the job last, so
llama-server reuses the cached prompt prefix and reads only the job's
own few hundred tokens after the first request.

    python bench/run_scoring.py MODEL FIXTURE --compact bench/results/map/F1/gold.json [--cv profile.json]

Writes bench/results/scoring/<FIXTURE>/<LABEL>.json; score.py scores it.
"""
import argparse
import datetime
import json
import os
import re
import sys
import time

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # repo root, for jobfit and bench

from bench.fixture import RESULTS_DIR, Fixture
from bench.title_match import match

# The CV and preferences come first in both steps' prompts, so llama-server
# reuses that cached prefix across every request of a run.
HEAD = """Candidate CV:
{cv}

Candidate preferences:
{preferences}

"""

INSTRUCTIONS = HEAD + """You are judging whether one job opening suits this candidate.

Rules:
- Facts about the job come only from the job text below. The CV is only for judging fit.
- The work arrangement was read from the job's page by code: take it as given.
- Judge the role itself: a job in a different discipline from the candidate's is a poor fit,
  even if a few words in its title match the CV.
- Apply: a strong fit worth applying to now. Maybe: a partial fit. Do not apply: a poor fit,
  or a location or arrangement the preferences rule out.
- Do not use em dashes. Do not use contractions. One sentence per line.

Answer in exactly this form:
WHY: <the main reason it fits, or does not>
CONCERN: <the main concern>
FIT: <score from 0 to 100>
DECISION: <Apply, Maybe or Do not apply>
ANGLE: <how the candidate should position the application>

The job:
"""

GRAMMAR = r"""root ::= "WHY: " line "CONCERN: " line "FIT: " score "\nDECISION: " decision "\nANGLE: " line
line ::= [^\n]{10,300} "\n"
score ::= [0-9] | [1-9] [0-9] | "100"
decision ::= "Apply" | "Maybe" | "Do not apply"
"""

COMPARE = HEAD + """These are the job openings found for this candidate, each with a one-line assessment:

{jobs}

Compare the jobs with each other. First list every job number once, from the best fit for this
candidate to the worst. Then list the numbers of the jobs worth applying to, or write none.
A job in a different discipline from the candidate's is a poor fit, even if a few words in its
title match the CV.

Answer in exactly this form:
ORDER: <numbers, best first, separated by commas>
APPLY: <numbers, or none>
"""

COMPARE_GRAMMAR = r"""root ::= "ORDER: " nums "\nAPPLY: " ( nums | "none" ) "\n"
nums ::= num ( ", " num )*
num ::= [1-9] | [1-9] [0-9]
"""

_FIELD_RE = re.compile(r"^(WHY|CONCERN|FIT|DECISION|ANGLE): (.*)$", re.M)


def job_text(job: dict) -> str:
    lines = [f"Title: {job['title']}", f"Company: {job.get('company') or 'Not listed'}"]
    if job.get("location"):
        lines.append(f"Location: {job['location']}")
    lines.append(f"Work arrangement: {job.get('work') or 'not stated'}")
    if job.get("details"):
        lines.append(f"From the page: {job['details']}")
    if job.get("closed"):
        lines.append("Posting: closed, no longer accepting applications")
    if job.get("employment"):
        lines.append(f"Employment type: {job['employment']}")
    if job.get("description"):
        lines.append(f"Job description:\n{job['description']}")
    return "\n".join(lines)


def add_pages(jobs: list[dict], fixture: str, limit: int) -> int:
    """Copy facts from the fixture's fetched posting pages into each job."""
    from bench.rescore_decisions import posting_pages

    pages = posting_pages(fixture)
    for job in jobs:
        page = pages.get(job["url"])
        if not page:
            continue
        if not page["found"]:
            job["closed"] = True
            continue
        if page.get("employment"):
            job["employment"] = page["employment"]
        if page.get("description"):
            job["description"] = page["description"][:limit]
    return sum(job["url"] in pages for job in jobs)


def ask(base_url: str, model: str, prefix: str, job: dict, max_tokens: int) -> dict:
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prefix + job_text(job)}],
        "temperature": 0,
        "seed": 42,
        "max_tokens": max_tokens,
        "grammar": GRAMMAR,
        "chat_template_kwargs": {"enable_thinking": False},
    }
    t0 = time.time()
    r = requests.post(f"{base_url.rstrip('/')}/chat/completions", json=body, timeout=1800)
    r.raise_for_status()
    resp = r.json()
    content = resp["choices"][0]["message"].get("content") or ""
    fields = dict(_FIELD_RE.findall(content))
    timings = resp.get("timings", {})
    return {
        "job": job, "url": job["url"], "title": job["title"], "company": job.get("company") or "Not listed",
        "secs": round(time.time() - t0, 1),
        "finish": resp["choices"][0].get("finish_reason"),
        "prompt_tokens": resp.get("usage", {}).get("prompt_tokens"),
        "prompt_read": timings.get("prompt_n"),  # tokens actually read; the rest came from the cache
        "output_tokens": resp.get("usage", {}).get("completion_tokens"),
        "raw": content,
        "fit": int(fields["FIT"]) if fields.get("FIT", "").isdigit() else None,
        "decision": fields.get("DECISION"),
        "why": fields.get("WHY"), "concern": fields.get("CONCERN"), "angle": fields.get("ANGLE"),
    }


def compare(base_url: str, model: str, head: str, answers: list[dict]) -> dict:
    """One request that sees every job side by side; returns the order and
    the apply set. Numbers the model repeats or invents are dropped; jobs it
    leaves out go last, in per-job fit order."""
    lines = []
    for n, a in enumerate(answers, 1):
        job = a["job"]
        lines.append(f"{n}. {job['title']} at {job.get('company') or 'Not listed'} "
                     f"(work arrangement: {job.get('work') or 'not stated'}): {a['why']}")
    body = {
        "model": model,
        "messages": [{"role": "user", "content": COMPARE.format(**head, jobs="\n".join(lines))}],
        "temperature": 0, "seed": 42, "max_tokens": 200, "grammar": COMPARE_GRAMMAR,
        "chat_template_kwargs": {"enable_thinking": False},
    }
    t0 = time.time()
    r = requests.post(f"{base_url.rstrip('/')}/chat/completions", json=body, timeout=1800)
    r.raise_for_status()
    resp = r.json()
    content = resp["choices"][0]["message"].get("content") or ""
    order_m = re.search(r"ORDER: (.*)", content)
    apply_m = re.search(r"APPLY: (.*)", content)
    valid = range(1, len(answers) + 1)
    order = []
    for x in re.findall(r"\d+", order_m.group(1) if order_m else ""):
        if int(x) in valid and int(x) not in order:
            order.append(int(x))
    missing = [n for n in sorted(valid, key=lambda n: -(answers[n - 1]["fit"] or 0)) if n not in order]
    apply = {int(x) for x in re.findall(r"\d+", apply_m.group(1) if apply_m else "") if int(x) in valid}
    timings = resp.get("timings", {})
    return {"raw": content, "order": order + missing, "missing": missing, "apply": sorted(apply),
            "secs": round(time.time() - t0, 1), "prompt_tokens": resp.get("usage", {}).get("prompt_tokens"),
            "prompt_read": timings.get("prompt_n"), "output_tokens": resp.get("usage", {}).get("completion_tokens")}


TIER_ORDER = {"Apply": 0, "Maybe": 1, "Do not apply": 2}
TIER_FOR_MATCH = {"match": "Apply", "unknown": "Maybe", "conflict": "Do not apply"}


def code_decisions(answers: list[dict], preferences: str) -> None:
    """Three tiers from the job title (bench/title_match.py): the role the
    preferences name is Apply, another discipline of that role is Do not
    apply, and a role code doesn't recognise is Maybe. Within a tier, jobs
    are ordered by the model's per-job fit score. The model's own decision
    is kept as model_decision."""
    for a in answers:
        a.setdefault("model_decision", a["decision"])
        a["title_match"] = match(a["title"], preferences)
        a["decision"] = TIER_FOR_MATCH[a["title_match"]]
    order = sorted(answers, key=lambda a: (TIER_ORDER[a["decision"]], -(a["fit"] or 0)))
    for rank, a in enumerate(order, 1):
        a["rank"] = rank


def build_report(answers: list[dict]) -> str:
    def cell(text):
        return str(text).replace("|", "/")

    ranked = sorted(answers, key=lambda a: (a.get("rank") or 0, -(a["fit"] or 0)))
    best = ranked[0]
    parts = ["# JobFit AI Report", "", "## Best Match", "",
             f"- **Role:** {best['title']}", f"- **Company:** {best['company']}",
             f"- **Apply decision:** {best['decision']}", f"- **Fit score:** {best['fit']}/100",
             f"- **Link:** [Apply here]({best['url']})", "",
             "**Why this is the best match:**", "", f"- {best['why']}", "",
             "## Ranked Jobs", "", "| Rank | Role | Company | Apply? | Fit | Link |", "| --- | --- | --- | --- | --- | --- |"]
    for i, a in enumerate(ranked, 1):
        parts.append(f"| {i} | {cell(a['title'])} | {cell(a['company'])} | {a['decision']} | {a['fit']}/100 | [Apply here]({a['url']}) |")
    parts += ["", "## Job Notes", ""]
    for i, a in enumerate(ranked, 1):
        parts += [f"### {i}. {a['title']} at {a['company']}", "",
                  f"- **Apply decision:** {a['decision']}", f"- **Fit score:** {a['fit']}/100",
                  f"- **Link:** [Apply here]({a['url']})", "",
                  "**Why it fits:**", "", f"- {a['why']}", "",
                  "**Concerns:**", "", f"- {a['concern']}", "",
                  "**Application angle:**", "", f"- {a['angle']}", ""]
    return "\n".join(parts).rstrip() + "\n"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("model")
    ap.add_argument("fixture")
    ap.add_argument("--compact", required=True, metavar="MAPFILE", help="gold.json or a run_map.py result")
    ap.add_argument("--cv", help="CV text file, or profile JSON with cv_text, for fixtures without their own")
    ap.add_argument("--base-url", default="http://pi5-llm-1:8091/v1")
    ap.add_argument("--max-tokens", type=int, default=400)
    ap.add_argument("--compare", action="store_true",
                    help="after the per-job answers, one request ranks all jobs side by side and picks those to apply to")
    ap.add_argument("--code-decisions", action="store_true",
                    help="take the apply decision and the tier order from the job title, not the model")
    ap.add_argument("--rebuild", metavar="RUNFILE",
                    help="no model requests: apply --code-decisions to a saved run's answers and save it under --label")
    ap.add_argument("--pages", type=int, nargs="?", const=6000, metavar="CHARS",
                    help="add each job's fetched posting page: description (up to CHARS, default 6000), "
                         "employment type, closed")
    ap.add_argument("--label")
    args = ap.parse_args()
    if args.rebuild:
        return rebuild(args)

    from jobfit.runner import expand_state_abbreviations

    fx = Fixture.load(args.fixture, args.cv)
    jobs = json.load(open(args.compact))["compact"]
    if args.pages:
        print(f"  posting pages for {add_pages(jobs, args.fixture, args.pages)} of {len(jobs)} jobs", flush=True)
    head = {"cv": fx.cv_text.strip(), "preferences": expand_state_abbreviations(fx.preferences)}
    prefix = INSTRUCTIONS.format(**head)
    started = datetime.datetime.now(datetime.timezone.utc).isoformat()
    t0 = time.time()
    answers = []
    for n, job in enumerate(jobs):
        a = ask(args.base_url, args.model, prefix, job, args.max_tokens)
        answers.append(a)
        print(f"  {time.strftime('%T')} job {n:2d} {a['secs']:>6}s read {a['prompt_read']}/{a['prompt_tokens']} "
              f"out {a['output_tokens']}  {a['fit']!s:>3} {a['decision'] or '?':<12} {job['title'][:40]}", flush=True)
    comparison = None
    if args.compare:
        comparison = compare(args.base_url, args.model, head, answers)
        for rank, n in enumerate(comparison["order"], 1):
            a = answers[n - 1]
            a["rank"] = rank
            a["model_decision"] = a["decision"]
            a["decision"] = "Apply" if n in comparison["apply"] else "Do not apply"
        print(f"  compare {comparison['secs']}s read {comparison['prompt_read']}/{comparison['prompt_tokens']}: "
              f"{comparison['raw'].strip()!r} missing {comparison['missing']}", flush=True)
    if args.code_decisions:
        code_decisions(answers, fx.preferences)
    run = {"track": "scoring", "comparison": comparison, "code_decisions": args.code_decisions, "pages": args.pages, "model": args.model, "fixture": args.fixture, "compact": args.compact,
           "started": started, "wall_secs": round(time.time() - t0, 1), "answers": answers,
           "report": build_report(answers)}
    out = save(run, args.fixture, args.label or args.model)
    print(f"{args.model} {args.fixture}: {len(answers)} jobs in {run['wall_secs']}s -> {out}")


def save(run: dict, fixture: str, label: str) -> str:
    out = os.path.join(RESULTS_DIR, "scoring", fixture, f"{label}.json")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    json.dump(run, open(out, "w"), indent=1)
    with open(out.removesuffix(".json") + ".md", "w") as f:
        f.write(run["report"])
    return out


def rebuild(args) -> None:
    if not args.label:
        raise SystemExit("--rebuild needs --label, so the saved run is not overwritten")
    run = json.load(open(args.rebuild))
    fx = Fixture.load(args.fixture, args.cv)
    answers = run["answers"]
    for a in answers:
        # A comparison run's decision came from the comparison; the model's
        # own per-job decision is model_decision. Its rank is replaced too.
        a.pop("rank", None)
    code_decisions(answers, fx.preferences)
    run.update(code_decisions=True, rebuilt_from=args.rebuild, report=build_report(answers))
    out = save(run, args.fixture, args.label)
    tiers = [a["decision"] for a in answers]
    print(f"{args.fixture}: {tiers.count('Apply')} Apply, {tiers.count('Maybe')} Maybe, "
          f"{tiers.count('Do not apply')} Do not apply -> {out}")


if __name__ == "__main__":
    main()
